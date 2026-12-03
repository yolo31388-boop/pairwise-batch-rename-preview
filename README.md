# pairwise-batch-rename-preview

## 领域

应用开发

## 主题

批量重命名预检与回滚

## 说明

执行按实时重扫、大小写按临时名中转、撤销按映射日志。

## 目录

- `desktop/__init__.py`
- `desktop/batchrename.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_batchrename.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
