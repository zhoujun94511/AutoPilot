"""主窗口文件操作纯逻辑助手：路径计算、资源创建/重命名/删除、引用重定向与系统定位。

无 Qt / UI 依赖，供 ``FilesMixin`` 委托调用及单元测试直接复用。
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import uuid

from ...model import dataconfig as dataconfig_model
from ...model import serializer
from ...model.keyworddef import KeywordDef
from ...model.mapfile import MapFile, map_file_stem
from ...model.testcase import StepInnerCase, TestCase, TestSuite
from ...model.testplan import TestPlan
from ...runtime import subproc
from ...runtime.paths import to_native, validate_portable_name

_YAML_STEP_SUFFIXES = (
    ".tc.yaml",
    ".tc.yml",
    ".ts.yaml",
    ".ts.yml",
    ".ks.yaml",
    ".ks.yml",
)


def read_line_snippet(path: str, line: int) -> str:
    """读取文件指定 1-based 行内容，失败返回空串。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for ln, content in enumerate(fh, 1):
                if ln == line:
                    return content.rstrip("\n")
    except OSError:
        pass
    return ""


def reveal_path_in_os(path: str) -> None:
    """在系统文件管理器中定位指定路径（跨平台）。"""
    if sys.platform.startswith("win"):
        if os.path.isdir(path):
            os.startfile(path)  # noqa: S606
        else:
            subproc.popen(["explorer", "/select,", os.path.normpath(path)])
    elif sys.platform == "darwin":
        cmd = ["open", "-R", path] if os.path.isfile(path) else ["open", path]
        subproc.popen(cmd)
    else:
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        subproc.popen(["xdg-open", folder])


def paths_overlap(path_a: str, path_b: str) -> bool:
    """判断两路径是否相同或存在父子包含关系。"""
    a = os.path.normcase(os.path.realpath(path_a))
    b = os.path.normcase(os.path.realpath(path_b))
    return (
        a == b
        or a.startswith(b.rstrip(os.sep) + os.sep)
        or b.startswith(a.rstrip(os.sep) + os.sep)
    )


def resolve_save_path(
    source_path: str,
    project_dir: str,
    default_name: str,
    *,
    yaml_suffixes: tuple[str, ...],
    legacy_suffix: str,
    target_suffix: str,
    append_if_other: bool = False,
) -> str:
    """推导新格式 YAML 的保存路径：旧格式升级为 .yaml，未命名按工程根推导。"""
    path = source_path or ""
    if path.endswith(yaml_suffixes):
        return path
    if path.endswith(legacy_suffix):
        return path + ".yaml"
    if append_if_other and path:
        return path + target_suffix
    return os.path.join(
        project_dir or ".",
        validate_portable_name(default_name) + target_suffix,
    )


def create_project(parent: str, name: str) -> str:
    """建工程目录 + 自动骨架，返回工程路径（纯逻辑，供对话框与测试复用）。

    自动建工程级共享的「数据配置」骨架 config/DataConfig.properties（空模板、内容不写死，
    对标参考工具的新建工程行为）；用例/套件/对象库等业务内容仍由用户按需手动新建。
    """
    name = validate_portable_name(name)
    path = os.path.join(parent, name)
    os.makedirs(path, exist_ok=True)
    cfg_dir = os.path.join(path, "config")
    os.makedirs(cfg_dir, exist_ok=True)
    cfg = os.path.join(cfg_dir, "DataConfig.properties")
    if not os.path.exists(cfg):
        dataconfig_model.save(dataconfig_model.DataConfig(source_path=cfg), cfg)
    return path


def create_resource(kind: str, directory: str, name: str) -> str:
    """在 directory 下新建一个资源文件，返回其路径。kind: case/suite/map/dataconfig/testplan/keyword。"""
    name = validate_portable_name(name)
    os.makedirs(directory, exist_ok=True)

    def allocate(filename: str) -> str:
        candidate_path = os.path.join(directory, filename)
        if os.path.lexists(candidate_path):
            raise FileExistsError(f"目标资源已存在：{os.path.basename(candidate_path)}")
        return candidate_path

    if kind == "case":
        path = allocate(name + ".tc.yaml")
        serializer.save_testcase(TestCase(name=name, source_path=path), path)
    elif kind == "suite":
        path = allocate(name + ".ts.yaml")
        serializer.save_testsuite(TestSuite(name=name, source_path=path), path)
    elif kind == "map":
        path = allocate(name + ".map.yaml")
        serializer.save_mapfile(MapFile(name=name, source_path=path), path)
    elif kind == "dataconfig":
        path = allocate(name + ".properties")
        dataconfig_model.save(dataconfig_model.DataConfig(source_path=path), path)
    elif kind == "testplan":
        path = allocate(name + ".tp.yaml")
        serializer.save_testplan(TestPlan(name=name, source_path=path), path)
    elif kind == "keyword":
        path = allocate(name + ".ks.yaml")
        serializer.save_keyword(KeywordDef(ks_id=name, source_path=path), path)
    else:
        raise ValueError(f"未知资源类型: {kind}")
    return path


def create_folder(directory: str, name: str) -> str:
    name = validate_portable_name(name)
    path = os.path.join(directory, name)
    if os.path.lexists(path):
        raise FileExistsError(f"目标文件夹已存在：{name}")
    os.makedirs(path)
    return path


def rename_path(path: str, new_name: str) -> str:
    if not path or not os.path.lexists(path):
        raise FileNotFoundError(path or "待重命名路径为空")
    # Keep names portable across all three desktop targets.  ``basename``
    # only knows the host separator, so validate both separators here.
    new_name = validate_portable_name(new_name)
    newp = os.path.join(os.path.dirname(path), new_name)
    old_exact = os.path.normpath(os.path.abspath(path))
    new_exact = os.path.normpath(os.path.abspath(newp))
    if old_exact == new_exact:
        return path
    # Windows and common macOS volumes can be case-insensitive. A
    # case-only rename therefore looks like a collision until the source
    # is moved through a temporary sibling.
    same_entry = False
    if os.path.lexists(newp):
        try:
            same_entry = os.path.samefile(path, newp)
        except (OSError, ValueError):
            same_entry = False
        if not same_entry:
            raise FileExistsError(f"目标名称已存在：{new_name}")
    if same_entry:
        parent = os.path.dirname(path)
        tmp = os.path.join(
            parent,
            f".{os.path.basename(path)}.autopilot-rename-{uuid.uuid4().hex}",
        )
        os.rename(path, tmp)
        # noinspection PyBroadException
        try:
            os.rename(tmp, newp)
        except Exception:
            try:
                os.rename(tmp, path)
            except OSError:
                pass
            raise
        return newp
    os.rename(path, newp)
    return newp


def delete_path(path: str) -> None:
    if os.path.islink(path):
        os.unlink(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    else:
        os.remove(path)


def rebased_path(path: str, old: str, new: str) -> str:
    """Map a path that was observed after a rename back to its old name."""
    norm = os.path.normcase(os.path.normpath(path))
    new_norm = os.path.normcase(os.path.normpath(new))
    prefix = new_norm + os.sep
    if norm == new_norm:
        return old
    if norm.startswith(prefix):
        return os.path.join(old, os.path.relpath(path, new))
    return path


def rebase_relative_ref(
    ref: str,
    old_base: str,
    new_base: str,
    old: str,
    new: str,
) -> tuple[str, bool]:
    """Rewrite a relative project reference when its target was renamed."""
    raw = str(ref or "").strip()
    if not raw:
        return ref, False
    native = to_native(raw)
    target = native if os.path.isabs(native) else os.path.join(old_base, native)
    norm = os.path.normcase(os.path.normpath(target))
    old_norm = os.path.normcase(os.path.normpath(old))
    prefix = old_norm + os.sep
    if norm != old_norm and not norm.startswith(prefix):
        return ref, False
    target_new = (
        new if norm == old_norm else os.path.join(new, os.path.relpath(target, old))
    )
    if os.path.isabs(native):
        return target_new, True
    return os.path.relpath(target_new, new_base).replace(os.sep, "/"), True


def rewrite_reference_nodes(
    nodes,
    old_base: str,
    new_base: str,
    old: str,
    new: str,
) -> bool:
    changed = False
    for node in nodes or []:
        if isinstance(node, StepInnerCase):
            value, did_change = rebase_relative_ref(
                node.relative_path, old_base, new_base, old, new
            )
            if did_change:
                node.relative_path = value
                changed = True
        children = getattr(node, "children", None)
        if children:
            changed = (
                rewrite_reference_nodes(children, old_base, new_base, old, new)
                or changed
            )
    return changed


def reference_files(root: str, suffixes: tuple[str, ...], failures: dict[str, str]):
    if not root:
        return

    def on_error(error):
        failures[str(error.filename or root)] = str(error)

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        for filename in filenames:
            if filename.lower().endswith(suffixes):
                yield os.path.join(dirpath, filename)


def save_rebased_model(model, path: str) -> None:
    writers = {
        TestCase: serializer.save_testcase,
        TestSuite: serializer.save_testsuite,
        TestPlan: serializer.save_testplan,
        KeywordDef: serializer.save_keyword,
        MapFile: serializer.save_mapfile,
    }
    staged = ""
    try:
        with tempfile.NamedTemporaryFile(
            dir=os.path.dirname(path),
            prefix=".autopilot-refs-",
            suffix=".yaml",
            delete=False,
        ) as handle:
            staged = handle.name
        writers[type(model)](model, staged)
        shutil.copymode(path, staged)
        os.replace(staged, path)
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)


def persist_rebased_models(
    root: str,
    yaml_suffixes: tuple[str, ...],
    kinds: tuple[str, ...],
    rewrite,
    open_docs: list[dict],
    failures: dict[str, str],
) -> None:
    # Rewrite the saved YAML and the editor buffer independently. The buffer can
    # contain unrelated edits that the user has not chosen to save.
    for path in reference_files(root, yaml_suffixes, failures):
        try:
            model = serializer.load(path)
            if rewrite(model, path):
                save_rebased_model(model, path)
        except (
            OSError,
            AttributeError,
            TypeError,
            ValueError,
            serializer.yaml.YAMLError,
        ) as exc:
            failures[path] = str(exc)

    for doc in open_docs:
        if doc.get("kind") not in kinds:
            continue
        path = doc.get("path") or ""
        rewrite(doc["model"], path)
        baseline = doc.get("saved_model")
        if baseline is not None and path and path not in failures:
            rewrite(baseline, path)


def rewrite_project_references(
    root: str,
    old: str,
    new: str,
    open_docs: list[dict],
    failures: dict[str, str] | None = None,
) -> None:
    """持久化内嵌用例路径，同时保留旧工程的 XML 格式。"""
    failures = {} if failures is None else failures
    from ...runtime.legacy_references import rewrite_legacy_references

    if not root:
        return
    for path in reference_files(root, (".tc", ".ts", ".ks", ".tp"), failures):
        try:
            rewrite_legacy_references(path, root, old, new, rebase_relative_ref)
        except (OSError, ValueError, TypeError) as exc:
            failures[path] = str(exc)

    def rewrite(model, doc_path: str) -> bool:
        new_base = os.path.dirname(doc_path) if doc_path else root
        old_base = (
            os.path.dirname(rebased_path(doc_path, old, new)) if doc_path else root
        )
        shells = getattr(model, "shells", None)
        if shells is None:
            return rewrite_reference_nodes(
                getattr(model, "steps", []), old_base, new_base, old, new
            )
        changed = False
        for shell in shells:
            changed = (
                rewrite_reference_nodes(shell.steps, old_base, new_base, old, new)
                or changed
            )
        return changed

    persist_rebased_models(
        root, _YAML_STEP_SUFFIXES, ("case", "suite", "keyword"), rewrite, open_docs, failures
    )


def rebase_testplan_refs(
    root: str,
    old: str,
    new: str,
    open_docs: list[dict],
    failures: dict[str, str] | None = None,
) -> None:
    """更新工程内测试计划对重命名资源的引用。"""
    failures = {} if failures is None else failures
    if not root:
        return
    old_root = rebased_path(root, old, new)

    def rewrite_path(value: str, *, allow_config: bool = False) -> str:
        if not value:
            return value
        updated, matched = rebase_relative_ref(value, old_root, root, old, new)
        native = to_native(value)
        if not matched and allow_config and not os.path.isabs(native):
            candidate = os.path.join("config", native)
            updated, matched = rebase_relative_ref(candidate, old_root, root, old, new)
        return updated if matched else value

    def rewrite(plan, _path: str) -> bool:
        members = [rewrite_path(member) for member in plan.members]
        dataconfig = rewrite_path(plan.dataconfig, allow_config=True)
        changed = members != plan.members or dataconfig != plan.dataconfig
        if changed:
            plan.members = members
            plan.dataconfig = dataconfig
        return changed

    persist_rebased_models(
        root, (".tp.yaml", ".tp.yml"), ("testplan",), rewrite, open_docs, failures
    )


def rebase_map_refs(
    root: str,
    old: str,
    new: str,
    open_docs: list[dict],
    failures: dict[str, str] | None = None,
) -> None:
    """更新用例/测试套/自定义关键字中的 ``map::文件::元素`` 引用。"""
    if os.path.isdir(new):
        return

    old_stem, new_stem = map_file_stem(old), map_file_stem(new)
    if not old_stem or not new_stem or old_stem == new_stem:
        return
    if new.lower().endswith((".map.yaml", ".map.yml")):
        try:
            saved_map = serializer.load(new)
            if isinstance(saved_map, MapFile) and saved_map.name == old_stem:
                saved_map.name = new_stem
                save_rebased_model(saved_map, new)
                for doc in open_docs:
                    if doc.get("kind") == "map" and doc.get("path") == new:
                        for model in (doc.get("model"), doc.get("saved_model")):
                            if isinstance(model, MapFile) and model.name == old_stem:
                                model.name = new_stem
        except (OSError, ValueError, TypeError, serializer.yaml.YAMLError) as exc:
            if failures is None:
                raise
            failures[new] = str(exc)
            return
    marker, replacement = f"map::{old_stem}::", f"map::{new_stem}::"

    def rewrite_nodes(nodes) -> bool:
        changed = False
        for node in nodes or []:
            for param in getattr(node, "params", []) or []:
                value = str(getattr(param, "value", "") or "")
                updated = value.replace(marker, replacement).replace(
                    f"map::{old_stem}.map::", f"map::{new_stem}.map::"
                )
                if updated != value:
                    param.value = updated
                    changed = True
            if rewrite_nodes(getattr(node, "children", []) or []):
                changed = True
        return changed

    def rewrite_model(model) -> bool:
        if hasattr(model, "shells"):
            changed = False
            for shell in model.shells:
                changed = rewrite_nodes(shell.steps) or changed
        else:
            changed = rewrite_nodes(getattr(model, "steps", []) or [])
        return changed

    persist_rebased_models(
        root,
        _YAML_STEP_SUFFIXES,
        ("case", "suite", "keyword"),
        lambda model, _path: rewrite_model(model),
        open_docs,
        {} if failures is None else failures,
    )


def rebase_file_references(
    root: str,
    old: str,
    new: str,
    open_docs: list[dict],
    failures: dict[str, str] | None = None,
) -> None:
    """更新工程内图片、应用包和数据池等实际文件路径引用。

    这些值既可能是工程相对路径，也可能是用户在文件选择器中留下的
    绝对路径；目录/文件重命名后两种形式都必须同步，否则运行时会在
    编辑器里看起来正常、执行时却找不到文件。
    """
    if not root:
        return
    old_base, new_base = rebased_path(root, old, new), root

    def rewrite_path(raw: str) -> tuple[str, bool]:
        value = str(raw or "")
        if not value.strip() or "${" in value or "COLUMN(" in value:
            return raw, False
        updated, changed = rebase_relative_ref(
            value.strip(), old_base, new_base, old, new
        )
        if not changed:
            return raw, False
        left = value[: len(value) - len(value.lstrip())]
        right = value[len(value.rstrip()) :]
        return left + updated + right, True

    def rewrite_datapool(spec: str) -> tuple[str, bool]:
        text = str(spec or "")
        match = re.match(
            r"^(\s*DATATABLE\s*\()(.*)(\)\s*)$", text, re.IGNORECASE | re.DOTALL
        )
        if match is None:
            return spec, False
        inner = match.group(2)
        source, sep, private = inner.rpartition(",")
        if not sep:
            source = inner
        if source.strip().upper() == "NONE":
            return spec, False
        source_new, changed = rewrite_path(source)
        if not changed:
            return spec, False
        return (
            match.group(1) + source_new + (sep + private if sep else "") + match.group(3),
            True,
        )

    def rewrite_nodes(nodes) -> bool:
        changed = False
        for node in nodes or []:
            if hasattr(node, "datapool"):
                value, did_change = rewrite_datapool(getattr(node, "datapool", ""))
                if did_change:
                    node.datapool = value
                    changed = True
            for param in getattr(node, "params", []) or []:
                pid = str(getattr(param, "param_id", "") or "")
                value = str(getattr(param, "value", "") or "")
                if "picture::" in value and value.strip().startswith("picture::"):
                    prefix, _, image = value.partition("picture::")
                    image_new, did_change = rewrite_path(image)
                    if did_change:
                        param.value = prefix + "picture::" + image_new
                        changed = True
                elif pid in {"appFile", "datapool_source_path"}:
                    value_new, did_change = rewrite_path(value)
                    if did_change:
                        param.value = value_new
                        changed = True
            if rewrite_nodes(getattr(node, "children", []) or []):
                changed = True
        return changed

    def rewrite_model(model) -> bool:
        if model is None:
            return False
        changed = False
        if hasattr(model, "datapool"):
            value, did_change = rewrite_datapool(getattr(model, "datapool", ""))
            if did_change:
                model.datapool = value
                changed = True
        shells = getattr(model, "shells", None)
        if shells is not None:
            for shell in shells:
                changed = rewrite_nodes(shell.steps) or changed
        else:
            changed = rewrite_nodes(getattr(model, "steps", []) or []) or changed
        return changed

    persist_rebased_models(
        root,
        _YAML_STEP_SUFFIXES,
        ("case", "suite", "keyword"),
        lambda model, _path: rewrite_model(model),
        open_docs,
        {} if failures is None else failures,
    )
