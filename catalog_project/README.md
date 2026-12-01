# 脱敏目录：字段投影与保留期来源

按读者生成档案目录的字段投影，并提供内审（被拦路径 + 保留期来源）与不可变快照复核。

## 文件

- `catalog.py`：全部实现，无第三方依赖（标准库）。
- `test_catalog.py`：28 个 unittest 用例。
- `demo.py`：端到端演示。

## 核心语义

| 规则 | 实现 |
| --- | --- |
| 字段结构至多三层 | `FieldDecl` 校验路径长度 ≤ 3 |
| 等名覆盖只能沿确定路径 | 仅完整路径命中 `merged` 才算覆盖；同名不同路径是独立字段 |
| 父合同最短保留期约束子字段 | 祖先声明保留期取最大值构成 floor，子声明 `< floor` 抛 `RetentionShortenedError` |
| 子模板只能加严显示条件 | 新读者集合必须是父有效集合的子集，否则抛 `DisplayLoosenedError` |
| 别名只读取符合显示条件的字段 | `resolve` 先做可见性过滤，再构建外部别名 |
| 同别名按完整路径消歧 | 外部完整路径仍不同则各自生成投影；折叠成同一外部路径则全部记 `alias_collision` 拦截 |
| 模板撤销只影响以后快照 | 快照在生成时固化模板链内容；`revoke` 只改变之后 `snapshot` 选取的链 |
| check_manifest 复算 | 从快照固化的链重建 Catalog，重算 `resolve`/`audit`，并校验链摘要 |

结构节点（未声明的中间路径分量，如 `party.tax.code` 中的 `tax`）不产生字段、
不参与保留期下限与可见性，只在外部路径中透传其名字。

## 上限

6 模板、16 声明、4 读者、路径 3 层；超出分别抛 `LimitExceededError` /
`StructureError`。任何声明非法都会整笔拒收，登记册保持原状。

## 运行

隔离模式（`-I` 不加载当前目录，避免植入模块）：

```powershell
python -I -B -m unittest discover -s . -t . -v   # 测试
python -I -B demo.py                              # 演示
```

## 主要 API

- `Catalog(readers)` / `add_template(tid, declarations, parent=...)` / `revoke(tid)`
- `decl(path, retention, readers, alias=None)`：`path` 可写 `"a.b.c"`
- `resolve(reader)` → `visible_paths`、`projections(path/external/alias)`、`blocked`
- `audit()` → `blocked`（含读者与拦截原因）、`retention_sources`（含 floor 与来源模板）
- `snapshot(id)` / `check_manifest(manifest)`
