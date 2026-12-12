"""Locate project files and use the existing Worker read and script boundaries."""

import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from . import files, scripts
from .policy import WorkError, reparse
from .projects import configured, directory, remember, write_settings
from .search_catalog import Catalog, filters, identity as file_identity, walk

SCRIPT_SUFFIXES = {".py", ".ps1", ".r", ".jl", ".js"}


def _projects(name, registered, options):
    locations = {path for value in options.get("roots", []) if (path := directory(value))}
    authorized = set(registered.values()) | locations
    if not name:
        return sorted(authorized), authorized
    if path := directory(name):
        return [path], authorized
    exact = {root for alias, root in registered.items() if alias.casefold() == name.casefold()}
    if exact:
        return sorted(exact), authorized
    matches = {root for alias, root in registered.items() if name.casefold() in alias.casefold()}
    budget = [8000]
    for location in sorted(authorized):
        for folder, _ in walk(location, 8, budget):
            if name.casefold() in folder.name.casefold():
                matches.add(folder)
    return sorted(matches), authorized


def _committed_files(git, root, day):
    if not git or not (root / ".git").exists() or not Path(git).is_absolute():
        return set()
    try:
        history = subprocess.run(
            [git, "--no-pager", "log", "-64", "--format=", "--name-only", "-z", f"--since={day}T00:00:00",
             f"--until={day + timedelta(days=1)}T00:00:00", "--"], cwd=root, capture_output=True, timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return {item.strip("\n").casefold() for item in history.stdout.decode("utf-8", "replace").split("\x00") if item}
    except (OSError, subprocess.TimeoutExpired):
        return set()


def _script_matches(roots, query, day, git, scan):
    query = query.casefold()
    matches = {}
    budget = [12000]
    for root in roots:
        committed = _committed_files(git, root, day) if day else set()
        for folder, names in walk(root, 7, budget, scan):
            for name in names:
                item = folder / name
                if item.suffix.casefold() not in SCRIPT_SUFFIXES:
                    continue
                relative = item.relative_to(root).as_posix().casefold()
                if query in {name.casefold(), relative}:
                    score = 5
                elif query and query in relative:
                    score = 4
                elif query in {"训练", "训练脚本", "train", "training"} and re.search("train|训练", name.casefold()):
                    score = 3
                else:
                    continue
                try:
                    if reparse(item) or not item.is_file():
                        continue
                    version = file_identity(item)
                except OSError:
                    continue
                modified = datetime.fromtimestamp(version[2] / 1e9)
                if day and modified.date() != day and relative not in committed:
                    continue
                matches[item] = (score, root, item, version, modified)
    return sorted(matches.values(), key=lambda x: (-x[0], -x[4].timestamp(), str(x[2])))[:10]


def _script(config, options, root, item):
    for alias, script in config.get("scripts", {}).items():
        if os.path.normcase(script["path"]) == os.path.normcase(str(item)):
            runner = scripts.approved_spec(script)
            if script.get("sha256") == runner["sha256"] and all(
                    script.get(key, runner[key]) == runner[key] for key in ("identity", "executable_identity")):
                return {**config, "scripts": {alias: runner}}, alias, False
            return {**config, "scripts": {"project-target": runner}}, "project-target", True
    runner = options.get("interpreters", {}).get(item.suffix.casefold())
    if not isinstance(runner, dict) or not Path(runner.get("executable", "")).is_absolute():
        return None, None, True
    spec = scripts.approved_spec({**runner, "path": str(item), "cwd": str(root)})
    return {**config, "scripts": {"project-target": spec}}, "project-target", True


async def lookup(runtime, context, output):
    params = context.params
    action, name, query = (params.get(key, "") for key in ("operation", "project", "query"))
    if (action not in {"find", "get", "run", "remember", "list", "forget"} or not isinstance(name, str) or len(name) > 260
            or not isinstance(query, str) or len(query) > 260 or any(ord(c) < 32 for c in name + query)):
        raise WorkError("invalid_argument")
    if not isinstance(params.get("filename_hint", ""), str) or not isinstance(params.get("search_text", ""), str):
        raise WorkError("invalid_argument")
    config, options, registered, saved = configured(runtime.config, runtime.state)
    if action == "list":
        return {"summary": "已登记项目：" + "、".join(sorted(registered)[:40]) if registered else "暂无已登记项目。"}
    if action == "forget":
        current = json.loads(saved.read_text(encoding="utf-8")) if saved.is_file() else {}
        if name not in current.get("projects", {}):
            return {"summary": "没有这个由聊天记住的项目别名。"}
        del current["projects"][name]
        write_settings(saved, current)
        return {"summary": f"已移除项目别名「{name}」。"}
    roots, authorized = await runtime._thread(_projects, name, registered, options)
    if not roots and authorized and name and action in {"find", "get"} and not Path(name).is_absolute():
        # Unregistered project names are location hints, never new grants.
        roots = sorted(authorized)
        params = {**params, "location": (name + " " + params.get("location", "")).strip()}
    if not roots:
        answer = await context.request("waiting_input", {"prompt": "请回复要找的项目目录完整路径。"})
        if not (root := directory(answer.strip().strip('"'))):
            raise WorkError("target_missing")
        roots = [root]
        # An absolute directory supplied in response authorizes reading it for this request.
        authorized.add(root)
    if action == "remember":
        if len(roots) != 1 or not query:
            raise WorkError("invalid_argument")
        remember(saved, "projects", query, str(roots[0]), config=runtime.config)
        return {"summary": f"已记住项目「{query}」。"}
    scan = {}
    if action == "run":
        candidates = await runtime._thread(_script_matches, roots, query, filters(params)[0], config.get("git"), scan)
    else:
        catalog = await runtime._thread(Catalog, roots, authorized, params, context.live, scan)
        candidates = await runtime._thread(catalog.local, query)
        if (not candidates or candidates[0][0] == 0) and options.get("semantic_search") is True:
            from .search_agent import explore
            goal = params.get("search_text") or " ".join([query, *catalog.terms])
            candidates = await explore(runtime, context, catalog, goal) or candidates
    if scan.get("incomplete") and not candidates:
        raise WorkError("search_incomplete")
    if not candidates:
        raise WorkError("target_missing")
    warning = {"scan_complete": False, "summary": "已达到搜索上限，请缩小范围。"} if scan else {}
    if action == "find" and all(any(root.is_relative_to(base) for base in authorized) for _, root, *_ in candidates):
        return {**warning, "items": [{"path": f"{root.name}/{item.relative_to(root).as_posix()}"}
                          for _, root, item, _, _ in candidates]}
    best = [item for item in candidates if item[0] == candidates[0][0]][:3]
    _, root, item, identity, _ = best[0]
    selected_script = await runtime._thread(_script, config, options, root, item) if action == "run" else None
    register_script = False
    needs_scope = not any(root.is_relative_to(base) for base in authorized)
    if scan or best[0][0] == 0 or len(best) > 1 or needs_scope or selected_script and selected_script[2]:
        choices = []
        script_specs = []
        for index, (_, candidate_root, candidate, _, modified) in enumerate(best, 1):
            label = f"{candidate_root.parent.name}/{candidate_root.name}/{candidate.relative_to(candidate_root).as_posix()}"
            if action == "run":
                spec = await runtime._thread(_script, config, options, candidate_root, candidate)
                script_specs.append(spec)
                execution, alias, _ = spec
                label += (f"，解释器 {Path(execution['scripts'][alias]['executable']).name}"
                          if execution else "，未登记该类型的解释器")
            choices.append(f"{index}. {label}（{modified:%Y-%m-%d %H:%M}）")
        verb = {"find": "查看", "get": "发送", "run": "运行"}[action]
        index, preference = 0, None
        if len(best) == 1:
            prompt = f"只找到一个目标。请确认是否{verb}：\n{choices[0]}"
            if scan:
                prompt = "扫描未完成，可取消并缩小搜索范围。" + prompt
            if best[0][0] == 0:
                prompt = "只匹配了部分线索。" + prompt
            payload = {"prompt": prompt[:1200]}
            if action == "run":
                payload["choices"] = ["remember_project", "register_script"]
            answer = await context.request("waiting_approval", payload)
            preference = {"remember_project": "记住", "register_script": "登记脚本"}.get(answer)
            if not answer:
                raise asyncio.CancelledError
        else:
            extra = "回复「1 登记脚本」可允许之后运行相同版本。" if action == "run" else ""
            prompt = (f"请选择要{verb}的目标。引用这条提示回复编号即同意本次{verb}，例如「1」。"
                      "回复「1 记住」可同时记住项目。" + extra + "\n" + "\n".join(choices))
            reply = await context.request("waiting_input", {"prompt": prompt[:1200]})
            selection = re.fullmatch(r"\s*([1-3])\s*(记住|登记脚本)?\s*", reply)
            if not selection or int(selection[1]) > len(best):
                raise WorkError("invalid_argument")
            index, preference = int(selection[1]) - 1, selection[2]
        _, root, item, identity, _ = best[index]
        if preference == "记住":
            remembered = root.name if directory(name) else name or root.name
            remember(saved, "projects", remembered, str(root), config=runtime.config)
            registered[remembered] = root
        if action == "run":
            selected_script = script_specs[index]
            register_script = preference == "登记脚本"
    if await runtime._thread(file_identity, item) != identity:
        raise WorkError("target_changed")
    relative = item.relative_to(root).as_posix()
    project_ref = next((alias for alias, location in registered.items() if location == root), None)
    resolved = {**warning, **({"project_ref": project_ref} if project_ref else {})}
    if action == "run":
        execution, alias, fresh = selected_script
        if execution is None:
            raise WorkError("project_interpreter_unavailable")
        await runtime._thread(files._combined, {"roots": {"target": str(root)}}, "target", relative)
        result = await runtime.run_project_script(execution, {"script_id": alias, "args": {}}, context, output)
        if register_script and fresh:
            current = json.loads(saved.read_text(encoding="utf-8")) if saved.is_file() else {}
            key = next((key for key, value in current.get("scripts", {}).items()
                        if Path(value["path"]) == item), "project-" + uuid4().hex)
            remember(saved, "scripts", key, execution["scripts"][alias])
        return {**result, **resolved}
    if action == "find":
        return {"items": [{"path": f"{root.name}/{relative}"}], **resolved}
    artifact = await runtime._thread(files.get, {"roots": {"target": str(root)}},
                                     {"root": "target", "path": relative}, runtime.artifacts)
    return {"artifact": artifact, **resolved}
