"""六类事故场景的修复验证：实时重扫 / 临时名中转 / 扩展名独立段 /
映射日志撤销 / 事务回滚 / 冲突预检阻断。"""

import errno
import json
from pathlib import Path

import pytest

import desktop.batchrename as brp


def _make(root: Path, names):
    for name in names:
        (root / name).write_text(name, encoding="utf-8")


# 1. 预览之后目录里多出他人文件 -> 执行时实时重扫并阻断，绝不覆盖
def test_execution_rescans_and_blocks_on_new_collider(tmp_path):
    _make(tmp_path, ["a.txt", "b.txt"])
    # 预览时刻的计划：c.txt -> b.txt（预览时 c.txt 还不存在，属于待放入的新批次）
    plan = {
        "root": str(tmp_path),
        "entries": [{"old": "c.txt", "new": "b.txt"}],
    }
    # 用户确认期间别人往目录里放入了 c.txt，而目标 b.txt 一直被占用
    _make(tmp_path, ["c.txt"])
    result = brp.brp_atomic_batch(tmp_path, plan=plan)
    assert result["status"] == "blocked"
    assert result["reason"] == "collision"
    assert {p.name for p in tmp_path.iterdir()} == {"a.txt", "b.txt", "c.txt"}
    # 原始文件内容未被覆盖
    assert (tmp_path / "b.txt").read_text() == "b.txt"


# 2. 大小写不敏感文件系统上 A -> a：临时名中转，整批成功
def test_case_only_rename_uses_temp_relay(tmp_path):
    _make(tmp_path, ["Photo.JPG", "other.txt"])
    rule = ("replace", "P", "p")
    # 显式声明大小写不敏感（Linux 开发机默认敏感，CI 上用 flag 模拟）
    result = brp.brp_case_conflict(tmp_path, rule, execute=True, case_insensitive=True)
    assert result["status"] == "executed"
    assert result["case_only"] == [{"old": "Photo.JPG", "new": "photo.JPG"}]
    # 映射日志证明该条目走了临时名中转（先退到唯一临时名，再落到目标名）
    log = json.loads(Path(result["log_path"]).read_text())
    op = next(op for op in log["ops"] if op["old"] == "Photo.JPG")
    assert op["temp"] is not None and brp.TEMP_PREFIX in op["temp"]
    # 主机是大小写敏感的 Linux，因此物理上并存两个名字；
    # 不敏感系统上 Photo.JPG 会直接被中转成 photo.JPG
    physical = {p.name for p in tmp_path.iterdir() if p.is_file()}
    assert "photo.JPG" in physical
    assert (tmp_path / "photo.JPG").read_text() == "Photo.JPG"
    # 日志目录之外没有遗留临时名
    leftovers = [
        p for p in tmp_path.iterdir()
        if p.is_file() and p.name.startswith(brp.TEMP_PREFIX)
    ]
    assert leftovers == []


# 3. 扩展名是独立段：替换不会产生 .jpg.jpg
def test_extension_is_independent_segment(tmp_path):
    _make(tmp_path, ["holiday.jpg", "trip.jpg", "noext"])
    rows = brp.brp_ext_keep(("replace", "i", "I"), root=tmp_path)
    by_old = {r["old"]: r for r in rows}
    assert by_old["holiday.jpg"]["new"] == "holIday.jpg"
    assert by_old["holiday.jpg"]["ext_preserved"] is True
    assert by_old["noext"]["ext"] == ""
    assert by_old["noext"]["new"] == "noext"
    assert all(r["ext_preserved"] for r in rows)
    assert not any(r["new"].endswith(".jpg.jpg") for r in rows)


# 4. 撤销严格按映射日志：新名字已被后续文件占用也能正确恢复
def test_undo_uses_mapping_log_not_name_guess(tmp_path):
    _make(tmp_path, ["old1.txt", "old2.txt"])
    result = brp.brp_atomic_batch(tmp_path, ("prefix", "new_"))
    assert result["status"] == "executed"
    log_path = Path(result["log_path"])
    assert log_path.exists()
    # 用户后续又放进来一个恰好叫 old1.txt 的文件（按新名反推就会找错）
    (tmp_path / "old1.txt").write_text("intruder")
    undo = brp.brp_undo_log(tmp_path, log_path=log_path, action="undo")
    assert undo["status"] == "undone"
    assert {p.name for p in tmp_path.iterdir() if p.is_file()} == {
        "old1.txt", "old2.txt",
    }
    # 恢复回来的是原始内容，入侵者所在的命名空间没有污染恢复结果
    assert (tmp_path / "old1.txt").read_text() == "old1.txt"
    payload = json.loads(log_path.read_text())
    assert [op["old"] for op in payload["ops"]] == ["old1.txt", "old2.txt"]


# 5. 改名到一半磁盘写满：事务回滚，目录恢复原状，无新旧混杂
def test_disk_full_triggers_rollback(tmp_path, monkeypatch):
    _make(tmp_path, [f"f{i}.txt" for i in range(6)])
    real_rename = brp.os.rename
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        # 第一阶段 6 次全成功，第二阶段第 3 次报 ENOSPC
        if calls["n"] == 9:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_rename(src, dst)

    monkeypatch.setattr(brp.os, "rename", flaky)
    result = brp.brp_atomic_batch(tmp_path, ("prefix", "x_"))
    assert result["status"] == "rolled_back"
    assert result["reason"] == "disk_full"
    # 目录回到初始集合（映射日志目录除外），没有临时名残留、没有新名半落地
    assert {p.name for p in tmp_path.iterdir() if p.name != brp.LOG_DIR_NAME} == {
        f"f{i}.txt" for i in range(6)
    }
    assert all((tmp_path / f"f{i}.txt").read_text() == f"f{i}.txt" for i in range(6))


# 6. 冲突预检：目标已存在 / 批次内重名 / 源缺失 全部阻断
def test_collision_precheck_blocks_all_conflict_kinds(tmp_path):
    _make(tmp_path, ["a.txt", "b.txt", "occupied.txt"])
    # 批次内两个条目指向同一个新名；另有一个条目指向已存在的 occupied.txt
    plan = {
        "root": str(tmp_path),
        "entries": [
            {"old": "a.txt", "new": "same.txt"},
            {"old": "b.txt", "new": "same.txt"},
        ],
    }
    prompt = brp.brp_collision_prompt(tmp_path, plan)
    assert prompt["status"] == "blocked"
    types = {c["type"] for c in prompt["collisions"]}
    assert "duplicate_target" in types
    assert "阻断" in prompt["prompt"]

    plan2 = {
        "root": str(tmp_path),
        "entries": [{"old": "a.txt", "new": "occupied.txt"}],
    }
    prompt2 = brp.brp_collision_prompt(tmp_path, plan2)
    assert prompt2["status"] == "blocked"
    assert {c["type"] for c in prompt2["collisions"]} == {"target_exists"}
    # 预检只阻断、不改动任何文件
    assert (tmp_path / "occupied.txt").read_text() == "occupied.txt"

    # 源已被删除 -> missing_source（用静态合法的计划，避免与重复目标混淆）
    missing_plan = {
        "root": str(tmp_path),
        "entries": [{"old": "a.txt", "new": "renamed_a.txt"}],
    }
    (tmp_path / "a.txt").unlink()
    result = brp.brp_atomic_batch(tmp_path, plan=missing_plan)
    assert result["status"] == "blocked"
    assert result["reason"] == "source_changed"
    assert result["missing"] == ["a.txt"]


# 预检通过后正常执行的端到端链路
def test_happy_path_end_to_end(tmp_path):
    _make(tmp_path, ["report 1.docx", "report 2.docx"])
    dry = brp.brp_dry_run(tmp_path, ("replace", "report", "memo"))
    assert dry["status"] == "ready"
    assert len(dry["preview"]) == 2
    assert dry["executed"] == []  # 预览零写入

    result = brp.brp_atomic_batch(tmp_path, ("replace", "report", "memo"))
    assert result["status"] == "executed"
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == [
        "memo 1.docx", "memo 2.docx",
    ]

    metrics = brp.metrics_batchrename(result)
    assert metrics["executed"] == 2

    audit = brp.audit_batchrename(tmp_path)
    assert audit["batch_count"] == 1
    assert audit["total_ops"] == 2 and audit["total_completed"] == 2


# 确定性：同一输入两次构建结果完全一致
def test_determinism_and_replay(tmp_path):
    _make(tmp_path, ["a.txt", "b.txt"])
    det = brp.determinism_batchrename(tmp_path, ("suffix", "_v2"))
    assert det["deterministic"] is True

    plan = brp.build_batchrename(tmp_path, ("suffix", "_v2"))
    replay = brp.replay_batchrename(plan, tmp_path)
    assert replay["status"] == "executed"

    # 旧计划与当前规则推导结果不一致（目标名已被手工改过）时拒绝重放
    stale_plan = {
        "root": str(tmp_path),
        "rule": ("suffix", "_v2"),
        "entries": [
            {"old": "a.txt", "new": "a_stale.txt"},
            {"old": "b.txt", "new": "b_stale.txt"},
        ],
    }
    stale = brp.replay_batchrename(stale_plan, tmp_path)
    assert stale["status"] == "mismatch"


# 降级：非法规则不抛异常，退回“全部保持原名”的安全计划
def test_fallback_keeps_names_on_bad_rule(tmp_path):
    _make(tmp_path, ["a.txt"])
    plan = brp.fallback_batchrename(tmp_path, ("unknown_kind",))
    assert plan["degraded"] is True
    assert all(e["old"] == e["new"] for e in plan["entries"])


# 校验：含路径分隔符的非法目标名被静态拦截
def test_validate_rejects_path_separator(tmp_path):
    plan = {"entries": [{"old": "a.txt", "new": "sub/a.txt"}]}
    report = brp.validate_batchrename(plan)
    assert report["ok"] is False
    assert report["errors"][0]["reason"] == "含路径分隔符或空字符"


# 计划可序列化往返（load 重建）
def test_plan_roundtrip_via_json(tmp_path):
    _make(tmp_path, ["a.txt"])
    plan = brp.build_batchrename(tmp_path, ("prefix", "z_"))
    dump = tmp_path / "plan.json"
    dump.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    loaded = brp.load_batchrename(dump)
    assert loaded["entries"][0]["new"] == "z_a.txt"


# 链式改名与交换：目标名等于批次内其他成员的旧名，靠两阶段中转保证安全
def test_chain_and_swap_rename(tmp_path):
    _make(tmp_path, ["a", "b", "c"])
    chain = brp.brp_atomic_batch(tmp_path, plan={
        "root": str(tmp_path),
        "entries": [
            {"old": "a", "new": "b"},
            {"old": "b", "new": "c"},
            {"old": "c", "new": "a"},
        ],
    })
    assert chain["status"] == "executed"
    assert (tmp_path / "b").read_text() == "a"
    assert (tmp_path / "c").read_text() == "b"
    assert (tmp_path / "a").read_text() == "c"
    assert not list(tmp_path.glob(brp.TEMP_PREFIX + "*"))

    # 交换两个文件的名字，内容必须各归其位
    d2 = tmp_path / "swap"
    d2.mkdir()
    (d2 / "x").write_text("X")
    (d2 / "y").write_text("Y")
    swap = brp.brp_atomic_batch(d2, plan={
        "root": str(d2),
        "entries": [
            {"old": "x", "new": "y"},
            {"old": "y", "new": "x"},
        ],
    })
    assert swap["status"] == "executed"
    assert (d2 / "x").read_text() == "Y"
    assert (d2 / "y").read_text() == "X"


# 单整数契约探测：所有入口都返回非 None 的能力描述
@pytest.mark.parametrize("name", [
    "brp_dry_run", "brp_case_conflict", "brp_ext_keep", "brp_undo_log",
    "brp_atomic_batch", "brp_collision_prompt", "load_batchrename",
    "build_batchrename", "render_batchrename", "validate_batchrename",
    "metrics_batchrename", "audit_batchrename", "fallback_batchrename",
    "determinism_batchrename", "replay_batchrename",
])
def test_integer_probe_returns_descriptor(name):
    fn = getattr(brp, name)
    descriptor = fn(1)
    assert descriptor is not None
    assert descriptor["implemented"] is True
