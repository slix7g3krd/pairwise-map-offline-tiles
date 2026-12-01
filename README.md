# pairwise-map-offline-tiles

## 领域

应用开发

## 主题

离线地图瓦片清单与定位恢复

## 说明

瓦片按层级清单校验、定位按置信度淡入、离线包按区域编码隔离。

## 目录

- `mobile/__init__.py`
- `mobile/maptile.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_maptile.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
