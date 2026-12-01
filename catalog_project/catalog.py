# -*- coding: utf-8 -*-
"""脱敏目录：按读者的字段投影、保留期来源与快照复核。

语义概要
========
* 模板链：根模板即"父合同"，子模板通过 parent 指针挂在链上，至多 6 个模板、
  16 条声明、4 个读者，字段路径至多 3 层。
* 等名覆盖：子模板只能按完整确定路径覆盖已有字段；同名但路径不同属于独立字段，
  不构成覆盖。
* 保留期：一条字段的全部祖先声明构成保留期下限（floor），子声明只能加严（延长），
  缩短即抛 RetentionShortenedError 并整笔拒收。
* 显示条件：子模板只能收紧可见读者集合（沿链取交集），放宽即抛
  DisplayLoosenedError。
* 对外别名：只为符合显示条件的字段构建投影；同一别名落到不同具体路径时，若完整
  外部路径仍可消歧则各自生成，若折叠成同一条外部路径则全部拦截并记入内审。
* 快照：snapshot 生成时固化整条模板链的内容；模板撤销只影响此后生成的快照，
  check_manifest 始终从快照内固化的模板链复算读者视图与内审结果。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Iterable

MAX_TEMPLATES = 6
MAX_DECLARATIONS = 16
MAX_READERS = 4
MAX_DEPTH = 3


class CatalogError(ValueError):
    """本模块所有校验错误的基类。"""


class StructureError(CatalogError):
    """路径深度、孤儿路径、未知读者等结构性错误。"""


class LimitExceededError(CatalogError):
    """超过 6 模板 / 16 声明 / 4 读者上限。"""


class RetentionShortenedError(CatalogError):
    """子声明试图把保留期缩短到祖先下限以下。"""


class DisplayLoosenedError(CatalogError):
    """子声明试图放宽父模板的显示条件。"""


class TemplateRevokedError(CatalogError):
    """在已撤销模板上继续挂载子模板。"""


# ---------------------------------------------------------------- 基础数据结构

def _normalize_path(path: str | Iterable[str]) -> tuple[str, ...]:
    if isinstance(path, str):
        parts = tuple(p.strip() for p in path.split("."))
    else:
        parts = tuple(path)
    if not parts or any(not isinstance(p, str) or not p.strip() for p in parts):
        raise StructureError(f"非法路径: {path!r}")
    if len(parts) > MAX_DEPTH:
        raise StructureError(f"路径 {'.'.join(parts)} 超过 {MAX_DEPTH} 层")
    return parts


def join_path(path: tuple[str, ...]) -> str:
    return ".".join(path)


def prefixes(path: tuple[str, ...]) -> list[tuple[str, ...]]:
    return [path[:i] for i in range(1, len(path) + 1)]


def decl(path: str | Iterable[str], retention: int,
         readers: Iterable[str], alias: str | None = None) -> "FieldDecl":
    """便捷构造器：path 可写 'a.b.c'，readers 传可枚举读者 id。"""
    return FieldDecl(_normalize_path(path), retention, frozenset(readers), alias)


@dataclass(frozen=True)
class FieldDecl:
    """单条字段声明。"""
    path: tuple[str, ...]
    retention: int
    readers: frozenset[str]
    alias: str | None = None

    def __post_init__(self) -> None:
        if not self.path or any(not isinstance(p, str) or not p for p in self.path):
            raise StructureError(f"非法路径: {self.path!r}")
        if len(self.path) > MAX_DEPTH:
            raise StructureError(f"路径 {join_path(self.path)} 超过 {MAX_DEPTH} 层")
        if isinstance(self.retention, bool) or not isinstance(self.retention, int) \
                or self.retention <= 0:
            raise StructureError(f"保留期必须为正整数: {self.retention!r}")
        object.__setattr__(self, "readers", frozenset(self.readers))
        if self.alias is not None and (not isinstance(self.alias, str) or not self.alias):
            raise StructureError(f"非法别名: {self.alias!r}")

    def to_dict(self) -> dict:
        return {
            "path": list(self.path),
            "retention": self.retention,
            "readers": sorted(self.readers),
            "alias": self.alias,
        }


def decl_from_dict(data: dict) -> FieldDecl:
    return FieldDecl(tuple(data["path"]), data["retention"],
                     frozenset(data["readers"]), data["alias"])


@dataclass
class Template:
    tid: str
    parent: str | None
    declarations: tuple[FieldDecl, ...]
    revoked: bool = False

    def to_dict(self) -> dict:
        # 撤销状态不进快照：快照固化的是生成当时有效的模板链内容
        return {
            "tid": self.tid,
            "parent": self.parent,
            "declarations": [d.to_dict() for d in self.declarations],
        }


@dataclass
class MergedField:
    """一条具体路径沿模板链合并后的有效状态及来源。"""
    path: tuple[str, ...]
    readers: frozenset[str]
    retention: int
    alias: str | None
    retention_source: str
    readers_source: str
    alias_source: str | None
    declared_by: list[str]


# ---------------------------------------------------------------- 模板链与合并

class Catalog:
    def __init__(self, readers: Iterable[str]):
        rs = tuple(dict.fromkeys(readers))
        if not rs:
            raise StructureError("至少需要一个读者")
        if len(rs) > MAX_READERS:
            raise LimitExceededError(f"读者数 {len(rs)} 超过上限 {MAX_READERS}")
        self.readers: tuple[str, ...] = rs
        self.templates: dict[str, Template] = {}

    # ---- 注册与校验 -------------------------------------------------------

    def add_template(self, tid: str, declarations: Iterable[FieldDecl],
                     *, parent: str | None = None) -> Template:
        """登记模板并整条链校验；任一声明非法则整笔拒收，登记册保持不变。"""
        if tid in self.templates:
            raise CatalogError(f"模板 id 重复: {tid}")
        if parent is None:
            if self.templates:
                raise StructureError("根合同已存在，新模板必须指定 parent")
            parent_chain_ids: list[str] = []
        else:
            if parent not in self.templates:
                raise CatalogError(f"父模板不存在: {parent}")
            if self.templates[parent].revoked:
                raise TemplateRevokedError(f"父模板 {parent} 已撤销，不能继续挂载")
            parent_chain_ids = self._chain_ids(parent)

        if len(self.templates) + 1 > MAX_TEMPLATES:
            raise LimitExceededError(f"模板数超过上限 {MAX_TEMPLATES}")
        decls = tuple(declarations)
        total_decls = sum(len(t.declarations)
                          for t in self.templates.values()) + len(decls)
        if total_decls > MAX_DECLARATIONS:
            raise LimitExceededError(f"声明总数 {total_decls} 超过上限 {MAX_DECLARATIONS}")

        own_paths: set[tuple[str, ...]] = set()
        for d in decls:
            if not isinstance(d, FieldDecl):
                raise StructureError(f"不是 FieldDecl: {d!r}")
            if d.path in own_paths:
                raise StructureError(
                    f"模板 {tid} 内路径重复声明: {join_path(d.path)}")
            if not d.readers <= frozenset(self.readers):
                raise StructureError(
                    f"{join_path(d.path)} 引用了未登记读者: {sorted(d.readers - frozenset(self.readers))}")
            own_paths.add(d.path)

        # 先在模拟合并上校验，全部通过后才真正落库（原子拒收）
        merged = self._merge([self.templates[i] for i in parent_chain_ids])
        for d in sorted(decls, key=lambda d: len(d.path)):
            self._apply(d, tid, merged)

        tpl = Template(tid, parent, decls)
        self.templates[tid] = tpl
        return tpl

    def revoke(self, tid: str) -> None:
        """撤销模板：只影响此后生成的快照，既有快照因固化了链内容而不受影响。"""
        self.templates[tid].revoked = True

    def _chain_ids(self, leaf: str) -> list[str]:
        ids: list[str] = []
        cur: str | None = leaf
        while cur is not None:
            ids.append(cur)
            cur = self.templates[cur].parent
        return ids[::-1]

    def _active_chain_ids(self, leaf: str | None = None) -> list[str]:
        leaf = leaf or next(reversed(self.templates))
        ids = self._chain_ids(leaf)
        return [i for i in ids if not self.templates[i].revoked]

    def _merge(self, tpls: list[Template]) -> dict[tuple[str, ...], MergedField]:
        merged: dict[tuple[str, ...], MergedField] = {}
        for t in tpls:
            for d in sorted(t.declarations, key=lambda d: len(d.path)):
                self._apply(d, t.tid, merged)
        return merged

    def _apply(self, d: FieldDecl, tid: str,
               merged: dict[tuple[str, ...], MergedField]) -> None:
        p = d.path
        # 结构（孤儿判定）：根模板（merged 为空）声明的路径自成根树，天然合法；
        # 非根模板引入嵌套路径时，其根段必须已在父链声明（沿确定字段树下钻），
        # 否则是一棵无法挂接的无根树。中间路径分量若未声明即为纯结构节点，透传。
        if len(p) > 1 and merged and p[:1] not in merged:
            raise StructureError(
                f"孤儿路径 {join_path(p)}：根字段 {join_path(p[:1])} 未在父模板声明")

        # 保留期下限：本路径及其全部祖先的现有保留期取最大值
        floor, floor_source = 0, None
        for pre in prefixes(p):
            f = merged.get(pre)
            if f is not None and f.retention > floor:
                floor, floor_source = f.retention, f.retention_source
        if d.retention < floor:
            raise RetentionShortenedError(
                f"{join_path(p)} 保留期 {d.retention} 短于下限 {floor}"
                f"（来源 {floor_source}），缩短保留期被拒")

        if p in merged:  # 等名覆盖：完整路径命中才算覆盖
            prev = merged[p]
            if not d.readers <= prev.readers:
                raise DisplayLoosenedError(
                    f"{join_path(p)} 读者 {sorted(d.readers)} 超出父模板有效集合"
                    f" {sorted(prev.readers)}，显示条件只能加严")
            merged[p] = replace(
                prev,
                readers=prev.readers & d.readers,
                retention=d.retention,  # 已验证 >= floor >= prev.retention
                alias=d.alias if d.alias is not None else prev.alias,
                retention_source=tid,
                readers_source=tid if d.readers != prev.readers else prev.readers_source,
                alias_source=tid if d.alias is not None else prev.alias_source,
                declared_by=prev.declared_by + [tid],
            )
        else:
            merged[p] = MergedField(
                path=p,
                readers=frozenset(d.readers),
                retention=d.retention,
                alias=d.alias,
                retention_source=tid,
                readers_source=tid,
                alias_source=tid if d.alias is not None else None,
                declared_by=[tid],
            )

    def effective_fields(self, leaf: str | None = None,
                         only_active: bool = True
                         ) -> tuple[dict[tuple[str, ...], MergedField], list[str]]:
        """返回合并后的有效字段表与实际参与合并的模板 id 链。"""
        leaf = leaf or next(reversed(self.templates))
        ids = self._active_chain_ids(leaf) if only_active else self._chain_ids(leaf)
        if not ids:
            raise CatalogError("链上没有有效模板")
        return self._merge([self.templates[i] for i in ids]), ids

    # ---- 读者视图 resolve --------------------------------------------------

    def _visibility(self, reader: str,
                    merged: dict[tuple[str, ...], MergedField]
                    ) -> tuple[list[tuple[str, ...]], list[dict]]:
        visible: list[tuple[str, ...]] = []
        blocked: list[dict] = []
        for p in sorted(merged):
            f = merged[p]
            if reader not in f.readers:
                blocked.append({"path": join_path(p), "reason": "condition",
                                "detail": {"source": f.readers_source}})
                continue
            hidden_ancestor = next(
                (pre for pre in prefixes(p)[:-1]
                 if pre in merged and reader not in merged[pre].readers),
                None)
            if hidden_ancestor is not None:
                blocked.append({"path": join_path(p), "reason": "ancestor_hidden",
                                "detail": {"blocked_ancestor": join_path(hidden_ancestor)}})
                continue
            visible.append(p)
        return visible, blocked

    def _external_path(self, p: tuple[str, ...],
                       merged: dict[tuple[str, ...], MergedField]) -> tuple[str, ...]:
        # 结构节点没有声明，直接透传其路径分量；声明字段才使用对外别名
        return tuple(merged[pre].alias or pre[-1]
                     if pre in merged else pre[-1] for pre in prefixes(p))

    def resolve(self, reader: str, leaf: str | None = None) -> dict:
        """给出某读者可见的具体路径、对外别名投影与被拦路径。"""
        merged, _ = self.effective_fields(leaf)
        visible, blocked = self._visibility(reader, merged)

        external = {p: self._external_path(p, merged) for p in visible}
        buckets: dict[tuple[str, ...], list[tuple[str, ...]]] = {}
        for p, ext in external.items():
            buckets.setdefault(ext, []).append(p)
        colliding = {p for ext, ps in buckets.items() if len(ps) > 1 for p in ps}

        projections = []
        for p in visible:
            if p in colliding:
                ext = external[p]
                blocked.append({
                    "path": join_path(p),
                    "reason": "alias_collision",
                    "detail": {"external": join_path(ext),
                               "conflicts": sorted(join_path(q)
                                                   for q in buckets[ext])},
                })
                continue
            projections.append({
                "path": join_path(p),
                "external": join_path(external[p]),
                "alias": merged[p].alias,
            })
        return {
            "reader": reader,
            "visible_paths": [join_path(p) for p in visible],
            "projections": projections,
            "blocked": sorted(blocked, key=lambda b: (b["path"], b["reason"])),
        }

    # ---- 内审：被拦路径 + 保留期来源 --------------------------------------

    def audit(self, leaf: str | None = None) -> dict:
        merged, _ = self.effective_fields(leaf)
        blocked: list[dict] = []
        for r in self.readers:
            for b in self.resolve(r, leaf)["blocked"]:
                blocked.append({"reader": r, **b})

        retention_sources = []
        for p in sorted(merged):
            f = merged[p]
            floor, floor_source = 0, None
            for pre in prefixes(p)[:-1]:  # 仅声明祖先构成下限，本路径保留期单列
                if pre not in merged:
                    continue  # 纯结构节点不产生保留期约束
                a = merged[pre]
                if a.retention > floor:
                    floor, floor_source = a.retention, a.retention_source
            retention_sources.append({
                "path": join_path(p),
                "retention": f.retention,
                "source": f.retention_source,
                "floor": floor,
                "floor_source": floor_source,
                "effective_retention": max(f.retention, floor),
                "declared_by": list(f.declared_by),
            })
        return {
            "blocked": sorted(blocked, key=lambda b: (b["reader"], b["path"], b["reason"])),
            "retention_sources": retention_sources,
        }

    # ---- 快照与 check_manifest --------------------------------------------

    @staticmethod
    def _digest(chain_dicts: list[dict]) -> str:
        canonical = json.dumps(chain_dicts, sort_keys=True, ensure_ascii=False,
                               separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def snapshot(self, manifest_id: str, *, leaf: str | None = None,
                 now: datetime | None = None) -> dict:
        """固化当前有效模板链，生成不可变快照（含读者视图与内审结果）。"""
        _, ids = self.effective_fields(leaf)
        chain = [self.templates[i].to_dict() for i in ids]
        return {
            "manifest_id": manifest_id,
            "created_at": (now or datetime.now(timezone.utc)).isoformat(),
            "readers": list(self.readers),
            "chain": chain,
            "digest": self._digest(chain),
            "views": {r: self.resolve(r, leaf=leaf) for r in self.readers},
            "audit": self.audit(leaf=leaf),
        }

    def check_manifest(self, manifest: dict) -> dict:
        """从快照固化的模板链复算读者视图与内审结果，逐项比对。"""
        rebuilt = Catalog(manifest["readers"])
        for td in manifest["chain"]:  # 链已按根→叶顺序固化
            rebuilt.add_template(
                td["tid"],
                [decl_from_dict(d) for d in td["declarations"]],
                parent=td["parent"],
            )
        actual_views = {r: rebuilt.resolve(r) for r in rebuilt.readers}
        actual_audit = rebuilt.audit()
        digest_ok = self._digest(manifest["chain"]) == manifest["digest"]

        view_mismatches = {
            r: {"stored": manifest["views"][r], "recomputed": actual_views[r]}
            for r in rebuilt.readers
            if manifest["views"].get(r) != actual_views[r]
        }
        audit_ok = manifest["audit"] == actual_audit
        return {
            "ok": digest_ok and not view_mismatches and audit_ok,
            "digest_ok": digest_ok,
            "view_mismatches": view_mismatches,
            "audit_mismatches": None if audit_ok else {
                "stored": manifest["audit"],
                "recomputed": actual_audit,
            },
        }


def manifest_to_json(manifest: dict) -> str:
    return json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)


def manifest_from_json(text: str) -> dict:
    return json.loads(text)
