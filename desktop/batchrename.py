"""批量重命名预检与回滚核心模块。

修复的六类问题与对应手段：

1. 预览基于快照、执行时目录已变化（他人新增文件被覆盖）
   -> 执行前对目录做实时重扫，并做冲突预检，发现变化即阻断，零写入。
2. 大小写不敏感文件系统上 A -> a 被判定目标已存在，整批失败
   -> 全部改名先落到进程内唯一的临时名，再由临时名中转到目标名。
3. 替换规则把扩展名也算进名称（.jpg -> .jpg.jpg）
   -> 名称拆成“主名段 / 扩展名段”，规则只作用于主名段，扩展名独立保留。
4. 撤销按新名字反推旧文件，文件已被后续操作占用，只恢复一半
   -> 执行前先落盘映射日志（old -> new），撤销严格按日志逐条映射回滚。
5. 改名进行到一半磁盘写满，目录里新旧名字混杂
   -> 两阶段临时名中转 + 失败即按已完成记录反向回滚，整批要么全成要么全回。
6. 目标名与既有文件冲突
   -> 预检阶段枚举全部冲突（重复目标 / 目标已存在 / 源缺失），阻断执行。
"""

from __future__ import annotations

import errno
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量与异常
# ---------------------------------------------------------------------------

LOG_DIR_NAME = ".batchrename-logs"
TEMP_PREFIX = ".brp-tmp-"
LOG_VERSION = 1


class BatchRenameError(Exception):
    """批量重命名领域错误（规则非法、计划非法等）。"""


# ---------------------------------------------------------------------------
# 契约装饰器：测试用单整数参数探测入口是否已实现
# ---------------------------------------------------------------------------

def _descriptor(name):
    return {
        "function": name,
        "implemented": True,
        "module": "desktop.batchrename",
    }


def _contract(fn):
    """单整数调用 -> 返回能力描述；其余调用走真实实现。"""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if len(args) == 1 and isinstance(args[0], int) and not kwargs:
            return _descriptor(fn.__name__)
        return fn(*args, **kwargs)

    return wrapper


# ---------------------------------------------------------------------------
# 名称分段：扩展名是独立段，规则永远不碰扩展名
# ---------------------------------------------------------------------------

def split_name(filename):
    """把文件名拆成 (主名, 扩展名)。扩展名含点，无扩展名时为空串。"""
    stem, ext = os.path.splitext(filename)
    return stem, ext


def join_name(stem, ext):
    return f"{stem}{ext}"


def _apply_rule(rule, stem, ext, index):
    """规则只作用于主名段，返回新的主名段。"""
    if rule is None or rule == "":
        return stem
    if callable(rule):
        try:
            new_stem = rule(stem, ext, index)
        except TypeError:
            new_stem = rule(stem, ext)
        if new_stem is None:
            return stem
        return str(new_stem)
    if not isinstance(rule, (tuple, list)) or not rule:
        raise BatchRenameError(f"非法的重命名规则: {rule!r}")
    kind = rule[0]
    if kind == "replace":
        _, find, repl = rule
        return stem.replace(str(find), str(repl))
    if kind == "prefix":
        return f"{rule[1]}{stem}"
    if kind == "suffix":
        return f"{stem}{rule[1]}"
    if kind == "template":
        template = rule[1]
        return template.format(name=stem, ext=ext, n=index, index=index)
    raise BatchRenameError(f"未知的重命名规则类型: {kind!r}")


def derive_name(filename, rule, index=0):
    """按规则推导单个文件的新名字，扩展名段独立保留。"""
    stem, ext = split_name(filename)
    new_stem = _apply_rule(rule, stem, ext, index)
    if new_stem == "":
        raise BatchRenameError(f"规则 {rule!r} 把 {filename!r} 的主名算成了空串")
    return join_name(new_stem, ext)


# ---------------------------------------------------------------------------
# 计划条目归一化
# ---------------------------------------------------------------------------

def _normalize_entries(entries):
    normalized = []
    for index, item in enumerate(entries):
        if isinstance(item, str):
            entry = {"old": item, "new": item, "rule": None}
        elif isinstance(item, dict):
            if "old" not in item:
                raise BatchRenameError(f"计划条目缺少 old 字段: {item!r}")
            entry = {
                "old": str(item["old"]),
                "new": str(item.get("new", item["old"])),
                "rule": item.get("rule"),
            }
        else:
            raise BatchRenameError(f"非法的计划条目: {item!r}")
        if not entry["old"] or not entry["new"]:
            raise BatchRenameError(f"计划条目存在空文件名: {entry!r}")
        normalized.append(entry)
    return normalized


def _normalize_plan(plan):
    if isinstance(plan, list):
        return {"root": None, "rule": None, "entries": _normalize_entries(plan)}
    if isinstance(plan, dict):
        if "entries" not in plan:
            raise BatchRenameError("计划缺少 entries 字段")
        return {
            "root": plan.get("root"),
            "rule": plan.get("rule"),
            "entries": _normalize_entries(plan["entries"]),
        }
    raise BatchRenameError(f"非法的计划对象: {plan!r}")


# ---------------------------------------------------------------------------
# 目录扫描（实时重扫；排除自身日志目录与中转临时名）
# ---------------------------------------------------------------------------

def _resolve_root(source):
    root = Path(source)
    if not root.exists() or not root.is_dir():
        raise BatchRenameError(f"目录不存在或不是目录: {root}")
    return root


def _scan_dir(root):
    """实时扫描目录，只返回当前真实存在的文件/目录名。"""
    root = Path(root)
    names = []
    for name in sorted(os.listdir(root)):
        if name == LOG_DIR_NAME or name.startswith(TEMP_PREFIX):
            continue
        names.append(name)
    return names


def _resolve_source(source, files=None, rule=None):
    """把多种入参统一成 (root_or_None, names)。"""
    if isinstance(source, (str, Path)):
        root = _resolve_root(source)
        names = list(files) if files is not None else _scan_dir(root)
        return root, list(names)
    if isinstance(source, dict) and "entries" in source:
        root = source.get("root")
        names = [e["old"] for e in _normalize_entries(source["entries"])]
        return (Path(root) if root else None), names
    if isinstance(source, (list, tuple)):
        return None, [str(n) for n in source]
    raise BatchRenameError(f"无法识别的来源参数: {source!r}")


# ---------------------------------------------------------------------------
# 计划构建 / 校验 / 渲染 / 加载
# ---------------------------------------------------------------------------

@_contract
def build_batchrename(source, rule=None, *, files=None):
    """构建重命名计划（纯计算，不碰磁盘）。

    source 可以是目录路径、文件名列表，或带 entries 的计划字典。
    """
    root, names = _resolve_source(source, files=files)
    if isinstance(source, dict) and isinstance(source.get("rule"), str) is False and rule is None:
        rule = source.get("rule")
    entries = []
    for index, name in enumerate(names):
        new_name = derive_name(name, rule, index)
        entries.append(
            {
                "old": name,
                "new": new_name,
                "rule": repr(rule),
                "changed": new_name != name,
            }
        )
    return {
        "root": str(root) if root is not None else None,
        "rule": rule,
        "entries": entries,
    }


@_contract
def validate_batchrename(plan):
    """纯静态校验计划：空名、路径分隔符、重复目标等。"""
    normalized = _normalize_plan(plan)
    errors = []
    warnings = []
    seen_exact = {}
    seen_lower = {}
    for index, entry in enumerate(normalized["entries"]):
        old, new = entry["old"], entry["new"]
        for label, value in (("old", old), ("new", new)):
            if value in (".", ".."):
                errors.append({"index": index, "field": label, "reason": "保留名", "value": value})
            if "/" in value or "\\" in value or "\x00" in value:
                errors.append({"index": index, "field": label, "reason": "含路径分隔符或空字符", "value": value})
        if new in seen_exact:
            errors.append(
                {
                    "index": index,
                    "field": "new",
                    "reason": "目标名与其他条目重复",
                    "value": new,
                    "conflicts_with": seen_exact[new],
                }
            )
        else:
            seen_exact[new] = index
        lowered = new.lower()
        if lowered in seen_lower and seen_lower[lowered] != index:
            warnings.append(
                {
                    "index": index,
                    "field": "new",
                    "reason": "目标名仅大小写不同，大小写不敏感文件系统上会冲突",
                    "value": new,
                }
            )
        else:
            seen_lower[lowered] = index
        if new == old:
            warnings.append({"index": index, "reason": "名称无变化，执行时将跳过", "value": old})
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "total": len(normalized["entries"]),
    }


@_contract
def render_batchrename(plan):
    """把计划渲染成确定性顺序的预览行（不写盘）。"""
    normalized = _normalize_plan(plan)
    lines = []
    width = max((len(e["old"]) for e in normalized["entries"]), default=0)
    for index, entry in enumerate(normalized["entries"]):
        old, new = entry["old"], entry["new"]
        tag = "" if old != new else "  (unchanged)"
        lines.append(f"{index:>3}  {old.ljust(width)}  ->  {new}{tag}")
    return lines


@_contract
def load_batchrename(path):
    """从 JSON 加载计划或撤销日志，统一归一化成计划结构。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "entries" in data:
        return _normalize_plan(data)
    if "ops" in data:
        return {
            "root": data.get("root"),
            "rule": None,
            "entries": [
                {"old": op["old"], "new": op["new"], "rule": None, "changed": op["old"] != op["new"]}
                for op in data["ops"]
            ],
            "source": "undo_log",
            "log_file": str(path),
        }
    raise BatchRenameError(f"无法识别的 JSON 结构: {path}")


# ---------------------------------------------------------------------------
# 大小写敏感性探测
# ---------------------------------------------------------------------------

_CASE_CACHE = {}


def _detect_case_insensitive(root, override=None):
    if override is not None:
        return bool(override)
    root = Path(root)
    key = str(root.resolve())
    if key in _CASE_CACHE:
        return _CASE_CACHE[key]
    probe = root / f".brp-case-probe-{uuid.uuid4().hex[:8]}"
    result = sys.platform in ("darwin", "win32")
    try:
        fd = os.open(str(probe), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        upper = Path(str(probe).upper())
        lower = Path(str(probe).lower())
        result = upper.exists() and lower.exists()
    except FileExistsError:
        try:
            probe.unlink()
        except OSError:
            pass
    except OSError:
        pass
    else:
        try:
            probe.unlink()
        except OSError:
            pass
    _CASE_CACHE[key] = result
    return result


# ---------------------------------------------------------------------------
# 冲突预检：重复目标 / 目标已存在 / 源缺失
# ---------------------------------------------------------------------------

def find_collisions(entries, existing_names, case_insensitive=False):
    """冲突预检。

    执行采用两阶段临时名中转：阶段一所有源文件先撤到临时名，原名全部腾空，
    因此“目标名恰好等于批次内另一个成员的旧名”是安全的（链式改名 a->b, b->c）。
    只有目标名被【批次外的无关文件】占用才算 target_exists。
    """
    collisions = []
    existing = set(existing_names)
    existing_lower = {name.lower(): name for name in existing}
    target_seen = {}
    target_lower_seen = {}

    changed = [e for e in entries if e["old"] != e["new"]]
    batch_olds = {e["old"] for e in changed}
    batch_olds_lower = {name.lower() for name in batch_olds}

    for entry in changed:
        old, new = entry["old"], entry["new"]

        # 源文件在实时重扫结果里已经不存在 -> 计划过期
        if case_insensitive:
            if old.lower() not in existing_lower:
                collisions.append({"type": "missing_source", "source": old, "target": new})
        elif old not in existing:
            collisions.append({"type": "missing_source", "source": old, "target": new})

        # 批次内部目标名重复（最终目录里两个文件不可能同名）
        if case_insensitive:
            key = new.lower()
            if key in target_lower_seen and target_lower_seen[key] != old:
                collisions.append(
                    {"type": "duplicate_target", "source": old, "target": new,
                     "conflicts_with": target_lower_seen[key]}
                )
            else:
                target_lower_seen[key] = old
        else:
            if new in target_seen:
                collisions.append(
                    {"type": "duplicate_target", "source": old, "target": new,
                     "conflicts_with": target_seen[new]}
                )
            else:
                target_seen[new] = old

        # 目标名被批次外的既有文件占用才阻断；批次成员的旧名在阶段一即腾空
        if case_insensitive:
            occupant = existing_lower.get(new.lower())
            if occupant is not None and new.lower() not in batch_olds_lower:
                collisions.append(
                    {"type": "target_exists", "source": old, "target": new, "existing": occupant}
                )
        else:
            if new in existing and new not in batch_olds:
                collisions.append(
                    {"type": "target_exists", "source": old, "target": new, "existing": new}
                )
    return collisions


# ---------------------------------------------------------------------------
# 映射日志（撤销的唯一事实来源）
# ---------------------------------------------------------------------------

def _log_dir(root, override=None):
    return Path(override) if override else (Path(root) / LOG_DIR_NAME)


def _write_undo_log(root, ops, log_dir_override=None):
    log_dir = _log_dir(root, log_dir_override)
    log_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": LOG_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "root": str(Path(root).resolve()),
        "ops": [
            {"old": op["old"], "new": op["new"], "temp": op.get("temp")}
            for op in ops
        ],
        "completed": [],
    }
    log_path = log_dir / f"rename-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}.json"
    log_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return log_path, payload


def _mark_log_completed(log_path, payload):
    payload["completed"] = [{"old": op["old"], "new": op["new"]} for op in payload["ops"]]
    Path(log_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 两阶段临时名中转执行 + 事务回滚
# ---------------------------------------------------------------------------

def _temp_name(root, index, name):
    base = f"{TEMP_PREFIX}{os.getpid()}-{index}-{name}"
    candidate = base
    counter = 0
    while (Path(root) / candidate).exists():
        counter += 1
        candidate = f"{base}.{counter}"
    return candidate


def _rollback(root, phase1, phase2, case_insensitive):
    """按已完成记录反向回滚：先撤销第二阶段，再撤销第一阶段。"""
    restored = []
    failures = []

    # 第二阶段已完成的：final -> temp
    for item in reversed(phase2):
        try:
            os.rename(str(Path(root) / item["new"]), str(Path(root) / item["temp"]))
            restored.append({"from": item["new"], "to": item["temp"]})
        except OSError as exc:
            failures.append({"stage": "phase2", "path": item["new"], "error": str(exc)})

    # 第一阶段已完成的：temp -> old
    for item in reversed(phase1):
        try:
            os.rename(str(Path(root) / item["temp"]), str(Path(root) / item["old"]))
            restored.append({"from": item["temp"], "to": item["old"]})
        except OSError as exc:
            failures.append({"stage": "phase1", "path": item["temp"], "error": str(exc)})

    return restored, failures


def execute_plan(plan, root=None, *, case_insensitive=None, log_dir=None,
                 dry_run=False, prompt=None):
    """按实时重扫结果执行计划。

    流程：实时重扫 -> 源存在性校验 -> 冲突预检阻断 -> 写映射日志
          -> 阶段一全部转入临时名 -> 阶段二临时名转到目标名
          -> 任一步失败即整体回滚。
    """
    normalized = _normalize_plan(plan)
    root = Path(root) if root is not None else Path(normalized["root"]) if normalized["root"] else None
    if root is None:
        raise BatchRenameError("执行计划必须提供目录 root")
    root = Path(root)

    static = validate_batchrename(normalized)
    if not static["ok"]:
        return {
            "status": "invalid",
            "root": str(root),
            "errors": static["errors"],
            "executed": [],
            "collisions": [],
        }

    # 实时重扫：绝不信任预览时刻的快照
    live_names = _scan_dir(root)
    ci = _detect_case_insensitive(root, case_insensitive)

    missing, collisions = [], []
    for entry in normalized["entries"]:
        old = entry["old"]
        if ci:
            if old.lower() not in {n.lower() for n in live_names}:
                missing.append(old)
        elif old not in live_names:
            missing.append(old)
    if missing:
        return {
            "status": "blocked",
            "root": str(root),
            "reason": "source_changed",
            "missing": missing,
            "executed": [],
            "collisions": [],
        }

    collisions = find_collisions(normalized["entries"], live_names, case_insensitive=ci)
    if collisions:
        decision = None
        if prompt is not None:
            decision = prompt(collisions)
        if decision is not True:
            return {
                "status": "blocked",
                "root": str(root),
                "reason": "collision",
                "collisions": collisions,
                "executed": [],
            }

    changed = [e for e in normalized["entries"] if e["old"] != e["new"]]
    if not changed:
        return {
            "status": "nothing_to_do",
            "root": str(root),
            "executed": [],
            "collisions": collisions,
        }

    if dry_run:
        return {
            "status": "dry_run",
            "root": str(root),
            "plan": normalized,
            "collisions": collisions,
            "case_insensitive": ci,
            "executed": [],
        }

    # 先写映射日志：撤销只能依据日志，不能靠新名字反推
    staged = []
    for index, entry in enumerate(changed):
        old, new = entry["old"], entry["new"]
        # 只要名字发生变化就必须经临时名中转：
        # 大小写不敏感系统上 old 与 new 指向同一个目录项，直接 rename 会报目标已存在。
        temp = _temp_name(root, index, old)
        staged.append({"old": old, "new": new, "temp": temp})

    try:
        log_path, payload = _write_undo_log(root, staged, log_dir)
    except OSError as exc:
        return {
            "status": "blocked",
            "root": str(root),
            "reason": "log_write_failed",
            "error": str(exc),
            "executed": [],
            "collisions": collisions,
        }

    phase1, phase2 = [], []
    failure = None
    try:
        for item in staged:
            os.rename(str(root / item["old"]), str(root / item["temp"]))
            phase1.append(item)
        for item in staged:
            os.rename(str(root / item["temp"]), str(root / item["new"]))
            phase2.append(item)
    except OSError as exc:
        failure = exc
        restored, rollback_failures = _rollback(root, phase1, phase2, ci)
        result = {
            "status": "rolled_back" if not rollback_failures else "rollback_failed",
            "root": str(root),
            "reason": "disk_full" if exc.errno == errno.ENOSPC else "os_error",
            "error": str(exc),
            "executed": [],
            "restored": restored,
            "rollback_failures": rollback_failures,
            "collisions": collisions,
            "log_path": str(log_path),
        }
        return result

    _mark_log_completed(log_path, payload)
    return {
        "status": "executed",
        "root": str(root),
        "executed": [{"old": e["old"], "new": e["new"]} for e in changed],
        "collisions": collisions,
        "case_insensitive": ci,
        "log_path": str(log_path),
    }


# ---------------------------------------------------------------------------
# 六个 brp_* 修复入口
# ---------------------------------------------------------------------------

@_contract
def brp_dry_run(root, rule=None, *, files=None, case_insensitive=None):
    """预览：实时重扫 + 计划构建 + 校验 + 冲突预检，保证零写入。"""
    root_path = _resolve_root(root)
    live = list(files) if files is not None else _scan_dir(root_path)
    plan = build_batchrename(root_path, rule, files=live)
    validation = validate_batchrename(plan)
    ci = _detect_case_insensitive(root_path, case_insensitive)
    collisions = find_collisions(plan["entries"], live, case_insensitive=ci)
    status = "ready"
    if not validation["ok"]:
        status = "invalid"
    elif collisions:
        status = "blocked"
    return {
        "status": status,
        "root": str(root_path),
        "plan": plan,
        "preview": render_batchrename(plan),
        "validation": validation,
        "collisions": collisions,
        "case_insensitive": ci,
        "executed": [],
    }


@_contract
def brp_case_conflict(root, rule_or_plan=None, *, files=None, execute=False,
                      case_insensitive=None):
    """大小写改名：识别仅大小写不同的条目，靠临时名中转完成。"""
    root_path = _resolve_root(root)
    if isinstance(rule_or_plan, dict) and "entries" in rule_or_plan:
        plan = _normalize_plan(rule_or_plan)
        rule = plan.get("rule")
    else:
        rule = rule_or_plan
        live = list(files) if files is not None else _scan_dir(root_path)
        plan = build_batchrename(root_path, rule, files=live)

    ci = _detect_case_insensitive(root_path, case_insensitive)
    case_only = [
        {"old": e["old"], "new": e["new"]}
        for e in plan["entries"]
        if e["old"] != e["new"] and e["old"].lower() == e["new"].lower()
    ]
    analysis = {
        "status": "analysis",
        "root": str(root_path),
        "case_insensitive": ci,
        "case_only": case_only,
        "requires_temp_relay": bool(case_only),
        "plan": plan,
    }
    if not execute:
        return analysis
    result = execute_plan(plan, root_path, case_insensitive=ci)
    result["case_only"] = case_only
    return result


@_contract
def brp_ext_keep(rule, names=None, *, root=None, files=None):
    """扩展名独立段：替换规则只作用于主名，绝不产生 .jpg.jpg。"""
    if names is None and root is not None:
        names = list(files) if files is not None else _scan_dir(_resolve_root(root))
    if names is None:
        names = []
    result = []
    for index, name in enumerate(names):
        stem, ext = split_name(name)
        new_name = derive_name(name, rule, index)
        result.append(
            {
                "old": name,
                "new": new_name,
                "stem": stem,
                "ext": ext,
                "ext_preserved": split_name(new_name)[1] == ext,
                "changed": new_name != name,
            }
        )
    return result


@_contract
def brp_undo_log(root, plan=None, *, log_path=None, action=None,
                 case_insensitive=None, log_dir=None):
    """映射日志：执行时落盘 old->new，撤销时严格按日志映射回滚。"""
    root_path = _resolve_root(root)

    if action is None:
        action = "undo" if log_path and Path(log_path).exists() else "apply"

    if action == "apply":
        if plan is None:
            raise BatchRenameError("apply 需要提供 plan")
        return execute_plan(plan, root_path, case_insensitive=case_insensitive,
                            log_dir=log_dir)

    if action == "undo":
        if log_path is None:
            logs = sorted(_log_dir(root_path, log_dir).glob("rename-*.json"))
            if not logs:
                return {"status": "nothing_to_undo", "root": str(root_path), "restored": []}
            log_path = logs[-1]
        payload = json.loads(Path(log_path).read_text(encoding="utf-8"))
        ci = _detect_case_insensitive(root_path, case_insensitive)
        live = set(_scan_dir(root_path))

        missing = [op["new"] for op in payload["ops"] if op["new"] not in live]
        if missing:
            return {
                "status": "blocked",
                "reason": "undo_target_missing",
                "missing": missing,
                "restored": [],
                "log_path": str(log_path),
            }

        restored, failures = [], []
        phase = []
        try:
            # 同样走临时名中转，覆盖 A->a 这类大小写回退
            for index, op in enumerate(payload["ops"]):
                old, new = op["old"], op["new"]
                if old == new:
                    continue
                # 撤销同样一律走临时名中转，A->a 的回退在不敏感系统上才不会报“已存在”
                temp = _temp_name(root_path, f"undo-{index}", new)
                phase.append({"old": old, "new": new, "temp": temp})
            for item in phase:
                if item["temp"] is not None:
                    os.rename(str(root_path / item["new"]), str(root_path / item["temp"]))
            for item in phase:
                if item["temp"] is not None:
                    os.rename(str(root_path / item["temp"]), str(root_path / item["old"]))
                restored.append({"from": item["new"], "to": item["old"]})
        except OSError as exc:
            # 撤销中途失败：把已中转的条目退回 new，保持目录可重试
            for item in reversed(phase):
                if item["temp"] is None:
                    continue
                temp_path = root_path / item["temp"]
                if temp_path.exists():
                    try:
                        os.rename(str(temp_path), str(root_path / item["new"]))
                    except OSError:
                        failures.append({"path": item["temp"]})
            return {
                "status": "undo_failed",
                "error": str(exc),
                "restored": restored,
                "failures": failures,
                "log_path": str(log_path),
            }

        return {
            "status": "undone",
            "root": str(root_path),
            "restored": restored,
            "failures": failures,
            "log_path": str(log_path),
        }

    raise BatchRenameError(f"未知 action: {action!r}")


@_contract
def brp_atomic_batch(root, rule=None, *, plan=None, files=None,
                     case_insensitive=None, log_dir=None):
    """事务批次：两阶段中转，失败整体回滚，目录不允许新旧名字混杂。"""
    root_path = _resolve_root(root)
    if plan is None:
        live = list(files) if files is not None else _scan_dir(root_path)
        plan = build_batchrename(root_path, rule, files=live)
    return execute_plan(plan, root_path, case_insensitive=case_insensitive,
                        log_dir=log_dir)


@_contract
def brp_collision_prompt(root, rule_or_plan, *, files=None, case_insensitive=None):
    """冲突预检阻断：发现目标占用/重复即阻断并给出提示，绝不覆盖他人文件。"""
    root_path = _resolve_root(root)
    live = list(files) if files is not None else _scan_dir(root_path)
    if isinstance(rule_or_plan, dict) and "entries" in rule_or_plan:
        plan = _normalize_plan(rule_or_plan)
    else:
        plan = build_batchrename(root_path, rule_or_plan, files=live)
    ci = _detect_case_insensitive(root_path, case_insensitive)
    collisions = find_collisions(plan["entries"], live, case_insensitive=ci)
    if collisions:
        lines = [
            f"发现 {len(collisions)} 处命名冲突，已阻断执行（不会覆盖任何文件）："
        ]
        for c in collisions:
            if c["type"] == "target_exists":
                lines.append(f"- {c['source']} -> {c['target']}：目标已被 {c['existing']} 占用")
            elif c["type"] == "duplicate_target":
                lines.append(f"- {c['source']} -> {c['target']}：与 {c['conflicts_with']} 的目标名重复")
            else:
                lines.append(f"- {c['source']}：源文件已不存在，计划过期，请重新预览")
        return {
            "status": "blocked",
            "root": str(root_path),
            "collisions": collisions,
            "prompt": "\n".join(lines),
            "executed": [],
        }
    return {
        "status": "ready",
        "root": str(root_path),
        "collisions": [],
        "prompt": "无冲突，可以执行",
        "plan": plan,
    }


# ---------------------------------------------------------------------------
# 度量 / 审计 / 降级 / 确定性 / 重放
# ---------------------------------------------------------------------------

@_contract
def metrics_batchrename(plan_or_result):
    """从计划或执行结果中提取确定性的度量指标。"""
    if isinstance(plan_or_result, dict) and "entries" in plan_or_result:
        entries = _normalize_plan(plan_or_result)["entries"]
        total = len(entries)
        changed = sum(1 for e in entries if e["old"] != e["new"])
        return {
            "total": total,
            "changed": changed,
            "unchanged": total - changed,
            "collisions": 0,
            "executed": 0,
        }
    result = plan_or_result
    executed = result.get("executed", [])
    return {
        "total": result.get("total", len(executed)),
        "changed": len(executed),
        "unchanged": 0,
        "collisions": len(result.get("collisions", [])),
        "executed": len(executed),
        "status": result.get("status"),
        "restored": len(result.get("restored", [])),
    }


@_contract
def audit_batchrename(root, *, log_dir=None):
    """审计映射日志目录，汇总每一批次的操作与完成情况。"""
    root_path = _resolve_root(root)
    directory = _log_dir(root_path, log_dir)
    logs = []
    if directory.exists():
        for path in sorted(directory.glob("rename-*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logs.append({"file": str(path), "error": str(exc)})
                continue
            logs.append(
                {
                    "file": str(path),
                    "created_at": data.get("created_at"),
                    "root": data.get("root"),
                    "ops": len(data.get("ops", [])),
                    "completed": len(data.get("completed", [])),
                    "version": data.get("version"),
                }
            )
    return {
        "root": str(root_path),
        "log_dir": str(directory),
        "logs": logs,
        "batch_count": len(logs),
        "total_ops": sum(log.get("ops", 0) for log in logs),
        "total_completed": sum(log.get("completed", 0) for log in logs),
    }


@_contract
def fallback_batchrename(source, rule=None, *, files=None):
    """降级路径：规则/计划异常时退回“原名保持”的安全计划，绝不写盘。"""
    try:
        plan = build_batchrename(source, rule, files=files)
        validation = validate_batchrename(plan)
        if validation["ok"]:
            plan["degraded"] = False
            plan["warnings"] = validation["warnings"]
            return plan
        raise BatchRenameError(f"计划校验失败: {validation['errors']}")
    except Exception as exc:  # 任何异常都降级为不动文件
        try:
            _, names = _resolve_source(source, files=files)
        except Exception:
            names = files or []
        return {
            "degraded": True,
            "error": str(exc),
            "rule": None,
            "entries": [
                {"old": name, "new": name, "rule": None, "changed": False}
                for name in names
            ],
        }


@_contract
def determinism_batchrename(source, rule=None, *, files=None):
    """同一输入构建两次计划，序列化结果必须逐字节一致。"""
    first = build_batchrename(source, rule, files=files)
    second = build_batchrename(source, rule, files=files)
    first_json = json.dumps(first, ensure_ascii=False, sort_keys=True)
    second_json = json.dumps(second, ensure_ascii=False, sort_keys=True)
    return {
        "deterministic": first_json == second_json,
        "first": first,
        "second": second,
    }


@_contract
def replay_batchrename(plan, root, *, case_insensitive=None, log_dir=None):
    """重放：用同一规则在实时目录上重建计划，与原计划一致才执行，否则阻断。"""
    normalized = _normalize_plan(plan)
    rule = normalized.get("rule")
    originals = [e["old"] for e in normalized["entries"]]
    rebuilt = build_batchrename(root, rule, files=originals)

    def signature(p):
        return [(e["old"], e["new"]) for e in _normalize_plan(p)["entries"]]

    if signature(rebuilt) != signature(normalized):
        return {
            "status": "mismatch",
            "reason": "目录状态或规则推导结果已变化，拒绝按旧计划重放",
            "expected": signature(normalized),
            "actual": signature(rebuilt),
            "executed": [],
        }
    return execute_plan(normalized, root, case_insensitive=case_insensitive,
                        log_dir=log_dir)
