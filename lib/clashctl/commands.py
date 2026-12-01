"""各子命令的实现。"""

import json
import os
import unicodedata
import re
import shutil
import time

from . import api, manifest, platform, probe
from .measure import measure

TEST_URLS = {
    "AI": "https://chatgpt.com/cdn-cgi/trace",
    "通用": "https://www.cloudflare.com/cdn-cgi/trace",
    "其他": "https://www.cloudflare.com/cdn-cgi/trace",
}


# ------------------------------------------------------------------ 查看

def _read(path, encoding="utf-8"):
    """读取文本文件；统一用 with，避免句柄泄漏"""
    with open(path, encoding=encoding) as handle:
        return handle.read()


def _write(path, text, encoding="utf-8"):
    """写入文本文件；统一用 with"""
    with open(path, "w", encoding=encoding) as handle:
        handle.write(text)


def _pad(text, width):
    """按显示宽度补空格：中文占两列，ljust 按字符数会错位"""
    used = sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)
    return text + " " * max(0, width - used)


def pool_order(pools, node_names=None):
    """地区池的展示顺序：与配置生成用同一份地区排序

    接口返回的键序不可靠（按字典序），命名线索由 manifest 从脚本源码还原。
    PREFER 内的地区按名单顺序；其余按实测节点数降序，相同则按在清单里
    首次出现的顺序（与 Script.js 的 regionCompare / byRegion 一致）。
    名字被订阅节点占用时会加避让后缀，用前缀匹配保证仍能归位。
    """
    try:
        with open(platform.script_path(), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return list(pools)
    prefer, alias, suffix = manifest.pool_name_hints(text)
    stats = manifest.region_stats(text, alias, suffix,
                                  alive=set(node_names) if node_names else None)
    ranked = []
    for cc in prefer:
        base = alias.get(cc, cc) + suffix
        match = next((n for n in pools if n == base or n.startswith(base + " ")), None)
        if match:
            ranked.append(match)
    tail = [n for n in pools if n not in ranked]
    # 长名优先，避免「印度」抢先匹配到「印度尼西亚池」
    bases = sorted(stats, key=len, reverse=True)

    def tail_key(pool_name):
        for base in bases:
            if pool_name == base or pool_name.startswith(base + " "):
                count, first = stats[base]
                return (0, -count, first)
        return (1, 0, 0)

    tail.sort(key=tail_key)
    return ranked + tail


def _chain(all_proxies, name):
    path = [name]
    for _ in range(4):
        nxt = all_proxies.get(name, {}).get("now")
        if not nxt or nxt in ("DIRECT", "REJECT"):
            break
        path.append(nxt)
        name = nxt
    return path


def status():
    proxies = api.proxies()
    services = api.service_groups(proxies)
    pools = pool_order(api.pool_groups(proxies), api.node_names(proxies))
    print("  " + _pad("服务分组", 14) + "链路")
    print("  " + "-" * 66)
    for name in services:
        chain = _chain(proxies, name)
        print("  " + _pad(name, 14) + (" -> ".join(chain[1:]) or str(proxies[name].get("now"))))
    print()
    print("  " + _pad("节点池", 14) + _pad("当前节点", 32) + "备选")
    print("  " + "-" * 66)
    for name in pools:
        value = proxies.get(name, {})
        print("  " + _pad(name, 14) + _pad(str(value.get("now")), 32)
              + str(len(value.get("all", []))) + " 个")


def regions():
    proxies = api.proxies()
    services = api.service_groups(proxies)
    pools = pool_order(api.pool_groups(proxies), api.node_names(proxies))
    print("  " + _pad("地区组", 14) + _pad("当前节点", 30) + "备选数")
    print("  " + "-" * 58)
    for name in services + pools:
        value = proxies.get(name, {})
        print("  " + _pad(name, 14) + _pad(str(value.get("now")), 30)
              + str(len(value.get("all", []))))
    print()
    labels = {"URLTest": "url-test 自动选最快", "Fallback": "fallback 取第一个可用",
              "Selector": "select 手动选择"}
    print("  节点池：" + "、".join("%s %s" % (n, labels.get(proxies[n]["type"], proxies[n]["type"]))
                                for n in pools))
    print("  其他：池外且实测通过的节点，select 手动挑选")
    print('  要钉死某个节点：clashctl use <服务组> "其他"，再 use "其他" <节点名>')


def nodes(target=""):
    proxies = api.proxies()
    if not target:
        print("  可用组：")
        for name in api.service_groups(proxies) + api.pool_groups(proxies):
            print("   - " + name)
        return
    value = proxies.get(target)
    if not value:
        print("  没有名为 %s 的组" % target)
        return
    members = value.get("all", [])
    print("  %s：当前 %s，共 %d 个" % (target, value.get("now"), len(members)))
    for index, name in enumerate(members[:40], 1):
        print("   %2d. %s%s" % (index, name, "   <- 当前" if name == value.get("now") else ""))
    if len(members) > 40:
        print("   ... 其余 %d 个省略" % (len(members) - 40))


def test(services=None):
    proxies = api.proxies()
    targets = services or api.service_groups(proxies)
    port = platform.mixed_port()
    for name in targets:
        url = next((u for base, u in TEST_URLS.items()
                    if name == base or name.startswith(base + " ")),
                   TEST_URLS["通用"])
        values = []
        for _ in range(3):
            try:
                _, _, ttfb = probe.fetch(url, proxy=("127.0.0.1", port), timeout=20)
                values.append(ttfb)
            except Exception:
                pass
        if values:
            values.sort()
            print("  " + _pad(name, 14) + " %6.2f s   %s" % (values[len(values) // 2] / 1000,
                                            [round(v / 1000, 2) for v in values]))
        else:
            print("  " + _pad(name, 14) + "   失败     （全部超时或不可达）")


def use(service, target):
    if not api.select(service, target):
        raise SystemExit("切换失败：%s -> %s" % (service, target))
    print("  %s -> %s" % (service, target))


# ------------------------------------------------------------------ 核验

def count_local_rules(text):
    """脚本里本地规则的条数：注入的 LOCAL_RULES_EXTRA + LOCAL_RULES（运行时私有规则排最前）"""
    total = 0
    for name in ("LOCAL_RULES", "LOCAL_RULES_EXTRA"):
        block = re.search(r"var %s = \[(.*?)\n\];" % name, text, re.S)
        if block:
            total += len(re.findall(r'^\s*"', block.group(1), re.M))
    return total


def _refresh(full=False, recheck=None):
    """核验入口：同一时刻只允许一个核验进程"""
    lock = platform.acquire_lock("refresh")
    if not lock:
        print("  已有核验在跑，本次跳过")
        return None
    try:
        return _refresh_locked(full=full, recheck=recheck)
    finally:
        platform.release_lock(lock)


def _refresh_locked(full=False, recheck=None):
    names = [n for n in api.node_names(api.proxies()) if not manifest.is_junk(n)]
    text = _read(platform.script_path())
    old = manifest.parse_manifest(text)
    if not full and not recheck and _subscription_changed():
        print("  订阅比上次核验新，旧标签可能已失效 → 本次全量重测")
        full = True
    full = manifest.resolve_full(full, recheck)
    if recheck:
        todo = [n for n in names if recheck in n]
        print("  抽查模式：只重测名字含「%s」的 %d 个节点" % (recheck, len(todo)))
    else:
        todo = manifest.compute_todo(names, old, full=full)
    if not todo:
        print("  清单已覆盖全部 %d 个节点，无需重测（强制全量加 --full）" % len(names))
        return True, False
    print("  待测 %d 个（清单已有 %d 个，跳过 %d 个）\n" % (len(todo), len(old), len(names) - len(todo)))
    results, truncated = measure(todo, fast=True)
    ok = sum(1 for value in results.values() if value[0])
    alive = set(names)
    merged = {k: v for k, v in old.items() if k in alive and k not in results}
    merged.update({k: v for k, v in results.items() if v[0]})
    print("\n  本次有响应 %d / %d，清单合计 %d 条" % (ok, len(results), len(merged)))
    if truncated:
        full = False
        print("  注意：本次未跑完，订阅版本戳不推进（下次仍会补测）")
    written, changed = _write_manifest(merged, text)
    if not written:
        return False, False
    _write_marker(len(merged), len(names), full)
    if not changed:
        return True, False

    ok, message = apply_live(merged)
    print("  " + message)
    return ok, changed


def _write_manifest(items, current):
    """写回清单；返回 (是否写入, 内容是否变化)。current 是调用方已读到的脚本内容。"""
    out = manifest.replace_block(current, items)
    if out is None:
        print("  警告：脚本里没找到 VERIFIED-EXITS 标记块，未写入")
        return False, False
    _write(platform.script_path(), out)
    print("  已写入 %d 个节点的实测结果 → %s" % (len(items), platform.script_path()))
    return True, out != current


def _script_const(name, fallback):
    """从 Script.js 读一个数值常量"""
    text = _script_source()
    if not text:
        return fallback
    match = re.search(r"var %s = (\d+)" % name, text)
    return int(match.group(1)) if match else fallback


def _script_list(name):
    """从 Script.js 读一个字符串数组常量"""
    text = _script_source()
    if not text:
        return []
    match = re.search(r"var %s = \[(.*?)\]" % name, text, re.S)
    return re.findall(r'"([^"]+)"', match.group(1)) if match else []


def _needs_restructure(items):
    """清单要求的组结构是否超出了「只重排池成员」能表达的范围

    返回提示语（需要重启），结构一致时返回空串。
    """
    try:
        with open(platform.generated_config(), encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return ""

    pools = []
    block = text.splitlines()
    for idx, line in enumerate(block):
        if (line.startswith("- name: ") and idx + 2 < len(block)
                and block[idx + 1] == "  type: url-test"
                and block[idx + 2] == "  proxies:"):
            members = []
            for nxt in block[idx + 3:]:
                if not nxt.startswith("  - "):
                    break
                members.append(_unquote_yaml(nxt[4:]))
            pools.append((line[len("- name: "):].strip(), members))
    if not pools:
        return ""

    by_region = {}
    for name, (cc, ms) in items.items():
        if cc:
            by_region.setdefault(cc, []).append(name)
    # 与 Script.js 一致：候选地区按「PREFER 优先 + 其余按节点数降序」排序，
    # 最多建 MAX_POOLS 个池；已建满时不会再有新池，也就谈不上结构变化。
    max_pools = _script_const("MAX_POOLS", 8)
    prefer = _script_list("PREFER")
    min_pool = _script_const("MIN_POOL", 3)
    candidates = [cc for cc, names in by_region.items() if len(names) >= min_pool]
    candidates.sort(key=lambda cc: (prefer.index(cc) if cc in prefer else len(prefer),
                                    -len(by_region[cc])))
    wanted = set(candidates[:max_pools])
    have = set()
    for name, members in pools:
        cc = _pool_region(members, items, name)
        if cc:
            have.add(cc)

    # 已建好的池如果能覆盖「清单要求的建池集合 + 当前已有池」，结构就没变
    extra = have - wanted
    missing = wanted - have
    if missing:
        return ("新地区需要建池（%s），热重载只能改成员不能新增组，需要重启 Clash Verge"
                % "、".join(sorted(missing)))
    if extra:
        return ("有池已不再需要（%s），组结构变化需要重启 Clash Verge"
                % "、".join(sorted(extra)))
    return ""


def _other_group_gap(items):
    """「其他」组是否与清单不一致；一致返回空串

    热重载只能改池成员，「其他」组的变化必须靠重新生成配置才能体现。
    """
    try:
        proxies = api.proxies()
    except Exception:
        return ""
    snap = next((v for k, v in proxies.items()
                 if k == "其他" or k.startswith("其他 ")), None)
    if not snap:
        return ""
    members = [n for n in snap.get("all", []) if n not in ("DIRECT", "REJECT")]
    # 清单里有、但当前不在「其他」也不算问题：它们可能已经被收进池
    stale = [n for n in members if n not in items]
    if stale:
        return ("「其他」组里有 %d 个节点已不在清单中（如 %s），"
                "热重载改不到这个组，需要重启 Clash Verge" % (len(stale), stale[0]))
    return ""


def _live_mismatch(items, patched):
    """比较「补丁后的配置」与「内核实际成员」，返回不一致的组名列表

    补丁只针对文件；若上一次热重载中途失败，运行态可能与文件不同。
    这里以内核为准确认是否真的需要重载。
    """
    try:
        proxies = api.proxies()
    except Exception:
        return []          # 读不到就按需要重载处理，交回给调用方
    mismatched = []
    for name, value in proxies.items():
        if value.get("type") != "URLTest":
            continue
        pattern = (r"- name: %s\r?\n  type: url-test\r?\n  proxies:\r?\n"
                   r"((?:  - [^\r\n]+\r?\n)+)") % re.escape(name)
        want = re.search(pattern, patched)
        if not want:
            continue
        expected = [_unquote_yaml(l.rstrip("\r")[4:]) for l in want.group(1).splitlines()]
        live = value.get("all", [])
        if live[:len(expected)] != expected or len(live) != len(expected):
            mismatched.append(name)
    return mismatched


def apply_live(items, capacity=None):
    """把新清单应用到运行中的内核，不重启应用

    返回 (是否成功, 提示语)。失败时调用方仍可退回重启应用。
    """
    # 补丁只重排池成员，不会新增池、也不会更新「其他」与服务组成员。
    # 如果清单要求的结构与生成配置不一致，热重载无法表达，必须走重启。
    structural = _needs_restructure(items)
    if structural:
        return False, structural

    # 「其他」组的成员随清单变化（新增/失效节点都进这里），补丁改不到它。
    # 不检测就会「报成功但更新没生效」，所以这里比对后如实返回失败。
    other_gap = _other_group_gap(items)
    if other_gap:
        return False, other_gap

    if capacity is None:
        capacity = _script_const("POOL_CAP", 10)
    changed, patched = patch_running_config(items, capacity)
    if not patched:
        return False, "无法从生成配置读取当前结构，需要重启 Clash Verge 应用新清单"
    if not changed and not _live_mismatch(items, patched):
        return True, "运行中的配置已是最新，无需重载"
    started = time.time()
    if not patched.strip():
        return False, "补丁结果为空，拒绝写入，需要重启 Clash Verge"

    # 模式是运行态设置，不写在文件里（界面切换也只改内存）。
    # 整份 PUT 会让缺省项回落到文件值，把用户当前选的模式冲掉，
    # 所以显式带上当前模式，让热重载只更新池成员、不动模式。
    live_mode = api.current_mode()
    if not live_mode:
        # 读不到当前模式就没法保证不覆盖它，宁可回退重启也不要静默改掉用户的模式
        return False, "读不到当前出站模式，无法安全热重载，需要重启 Clash Verge"
    if re.search(r"(?m)^mode:\s*\S+", patched):
        patched = re.sub(r"(?m)^mode:\s*\S+", "mode: " + live_mode, patched, count=1)
    else:
        patched = "mode: " + live_mode + "\n" + patched
    ok, status, body = api.reload_config(patched)
    if ok:
        return True, "已热重载配置，%.2fs 生效，连接未中断" % (time.time() - started)
    return False, "热重载失败（HTTP %d：%s），需要重启 Clash Verge" % (status, body[:120])


# 会被 YAML 当成语法字符的字符集；出现在节点名里就必须加引号
_YAML_RISKY_CHARS = set("-?:,[]{}#&*!|>'\"%@`")
_YAML_RISKY_INSIDE = set(":#{}[],&*!|>'\"%@`")


def _yaml_scalar(value):
    """把节点名写成 YAML 标量：可能被误解析的才加引号

    普通名字（含中文、空格、加号）不加引号，保持配置文件可读。
    """
    if not value:
        return '""'
    # YAML 会把这些解析成 bool / null / 数字，必须加引号才能保持字符串
    lowered = value.lower()
    if lowered in ("true", "false", "yes", "no", "on", "off", "null", "~"):
        return '"%s"' % value
    try:
        float(value)
        return '"%s"' % value          # 纯数字（含 1.5 / 1e3 / .5）
    except ValueError:
        pass
    risky = (
        value[0] in _YAML_RISKY_CHARS
        or value[-1] == " "
        or value != value.strip()
        or any(ch in _YAML_RISKY_INSIDE for ch in value)
        or ": " in value or " #" in value
    )
    if not risky:
        return value
    return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"')


def _unquote_yaml(text):
    """还原我们自己写出去的引号形式；不认识的形式原样返回"""
    text = text.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        # 顺序：先把 \\ 还原成 \，再把 \" 还原成 "，避免 a\\"b 被误处理
        return text[1:-1].replace("\\\\", "\\").replace('\\"', '"')
    return text


def _script_source():
    """优先读部署到 Clash 的 Script.js，没有就回落到仓库里的源文件

    CI 与全新机器上还没有部署副本，此时仍要能解析 REGION_NAME 等常量。
    """
    candidates = [platform.script_path(),
                  os.path.join(project_root(), "clash", "Script.js")]
    for path in candidates:
        if path and os.path.exists(path):
            return _read(path)
    return ""


def _region_names():
    """Script.js 里的 REGION_NAME：中文名 → 地区代码（反向索引）

    直接从脚本读，不再另维护一份小表，避免出现「菲律宾池」这种表外组名。
    """
    text = _script_source()
    if not text:
        return {}
    block = re.search(r"var REGION_NAME = \{(.*?)\n  \};", text, re.S)
    if not block:
        return {}
    pairs = re.findall(r'(\w{2}):\s*"([^"]+)"', block.group(1))
    return {zh: cc for cc, zh in pairs}


def _region_from_name(group_name):
    """从组名反推地区代码（「香港池」→ HK）"""
    names = _region_names()
    # 长名优先，避免「美国」先命中「美国本土外小岛屿」之类
    for zh in sorted(names, key=len, reverse=True):
        if zh in group_name:
            return names[zh]
    return ""


def _pool_region(group_members, items, group_name=""):
    """判断一个 url-test 组属于哪个地区

    组名优先：组名是建池时按地区起的，比成员投票稳定。清单重测后节点出口会漂移
    （同名节点换落地是常态），靠成员投票会在漂移时误判成「需要新建池」进而强制重启。
    组名认不出时（例如自定义命名）才退回成员投票。
    """
    from_name = _region_from_name(group_name)
    if from_name:
        return from_name
    votes = {}
    for name in group_members:
        cc = items.get(name, ("", 0))[0]
        if cc:
            votes[cc] = votes.get(cc, 0) + 1
    if not votes:
        return ""
    best = max(votes.values())
    return sorted(cc for cc, count in votes.items() if count == best)[0]


def patch_running_config(items, capacity=None):
    """按新清单重排已生效配置里的池成员，供热重载使用

    清单变化只影响「哪些节点进哪个池、池内顺序」，不影响规则与组结构，
    因此可以只改生成配置里的 proxy-groups 段，不必重新合成整份配置。

    只处理同时具备 `type: url-test` 与 `proxies:` 的组；用 `use:`（provider）的组跳过，
    且只在所属块的 `  - ` 行范围内扫描，不会吃到下一个组的内容。
    返回 (是否改动, 新配置文本)。
    """
    if capacity is None:
        capacity = _script_const("POOL_CAP", 10)
    try:
        with open(platform.generated_config(), encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        print("  读不到生成配置：%s" % exc)
        return False, ""
    except UnicodeDecodeError as exc:
        print("  生成配置不是 UTF-8，跳过热重载：%s" % exc)
        return False, ""

    by_region = {}
    for name, (cc, ms) in items.items():
        if cc:
            by_region.setdefault(cc, []).append((name, ms))
    for cc in by_region:
        by_region[cc].sort(key=lambda pair: pair[1])

    lines = text.splitlines(keepends=True)
    newline = "\r\n" if text.count("\r\n") > text.count("\n") // 2 else "\n"
    out, changed, i = [], False, 0
    while i < len(lines):
        line = lines[i]
        header = re.match(r"- name: (\S.*?)\s*$", line.rstrip("\r\n"))
        is_pool = (header is not None and i + 1 < len(lines)
                   and lines[i + 1].rstrip("\r\n") == "  type: url-test")
        if not is_pool:
            out.append(line)
            i += 1
            continue

        # 先确定这个组的块边界：下一个顶格 `- ` 或文件结束
        block_end = i + 1
        while block_end < len(lines) and not lines[block_end].startswith("- "):
            block_end += 1
        block = [l.rstrip("\r\n") for l in lines[i:block_end]]

        proxies_at = next((k for k, l in enumerate(block) if l == "  proxies:"), None)
        if proxies_at is None:
            # 用 use:（provider）或没有成员列表，原样保留
            out.extend(lines[i:block_end])
            i = block_end
            continue

        members, tail = [], proxies_at + 1
        while tail < len(block) and block[tail].startswith("  - "):
            members.append(_unquote_yaml(block[tail][4:]))
            tail += 1
        rest = block[tail:]
        rest_lines = lines[i + tail:block_end]

        cc = _pool_region(members, items, header.group(1))
        candidate = [name for name, _ in by_region.get(cc, [])][:capacity] if cc else []
        fresh = candidate or members
        if fresh != members:
            changed = True

        out.extend(lines[i:i + proxies_at + 1])
        for name in fresh:
            out.append("  - %s%s" % (_yaml_scalar(name), newline))
        # 成员之后可能还有 url/interval 等字段
        out.extend(rest_lines)
        i = block_end
    return changed, "".join(out)


def _subscription_changed():
    prof = platform.profile_file()
    if not prof or not os.path.exists(prof):
        return False
    try:
        data = json.load(open(platform.marker_path(), encoding="utf-8"))
    except Exception:
        return True
    return manifest.needs_full_refresh(os.path.getmtime(prof), data.get("profile_mtime", 0))


def _write_marker(verified, total, full):
    marker = platform.marker_path()
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    try:
        old = json.load(open(marker, encoding="utf-8"))
    except Exception:
        old = {}
    prof = platform.profile_file()
    mtime = int(os.path.getmtime(prof)) if prof and os.path.exists(prof) else 0
    data = {
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "profile_mtime": mtime if full else int(old.get("profile_mtime", 0)),
        "verified_count": verified,
        "node_count": total,
        "last_full": full,
    }
    _write(marker, json.dumps(data, ensure_ascii=False))


def exit_check(which=None):
    """核验池内节点的出口是否符合预期"""
    proxies = api.proxies()
    pools = pool_order(api.pool_groups(proxies), api.node_names(proxies))
    text = _read(platform.script_path())
    verified = manifest.parse_manifest(text)
    expect = {}
    for pool in pools:
        ccs = {verified[n][0] for n in proxies[pool].get("all", []) if n in verified}
        expect[pool] = tuple(sorted(ccs))
    targets = pools if not which or which == "all" else [which]
    nodes = []
    for pool in targets:
        for node in proxies.get(pool, {}).get("all", []):
            if node not in nodes:
                nodes.append(node)
    if not nodes:
        print("  没有要检查的节点")
        return
    print("  检查 %d 个节点，启动临时实例测量\n" % len(nodes))
    results, _ = measure(nodes, fast=False)
    bad = 0
    for node in nodes:
        want = next((expect[p] for p in targets if node in proxies.get(p, {}).get("all", [])), ())
        cc, _ = results.get(node, ("", 0))   # 整轮超时被截断时该节点没有结果
        ok = cc in want
        bad += 0 if ok else 1
        print("  %-32s 出口=%-4s 期望=%-20s %s" % (node, cc or "失败", "/".join(want), "OK" if ok else "偏离"))
    print("\n  结论：%d/%d 符合预期%s" % (len(nodes) - bad, len(nodes), "" if bad == 0 else "，%d 个偏离" % bad))


# ------------------------------------------------------------------ 维护

def audit():
    text = _read(platform.script_path())
    local_count = count_local_rules(text)
    if not local_count:
        raise SystemExit("无法从脚本里解析本地规则")
    rules = api.rules()
    local, airport = rules[:local_count], rules[local_count:]

    def matches(rule, domain):
        kind, payload = rule.get("type"), str(rule.get("payload", "")).lower()
        domain = domain.lower()
        if kind == "DomainSuffix":
            return domain == payload or domain.endswith("." + payload)
        if kind == "Domain":
            return domain == payload
        if kind == "DomainKeyword":
            return payload in domain
        return False

    shadow = []
    for index, rule in enumerate(airport, local_count):
        if rule.get("type") not in ("DomainSuffix", "Domain"):
            continue
        for one in local:
            if matches(one, str(rule.get("payload", ""))):
                if one.get("proxy") != rule.get("proxy"):
                    shadow.append((index + 1, rule.get("proxy"), rule.get("payload"), one.get("proxy")))
                break
    print("  本地规则 %d 条 | 机场规则 %d 条 | 合计 %d" % (local_count, len(airport), len(rules)))
    print()
    print("【1】本地规则吞掉机场规则（目标不同）: %d 条" % len(shadow))
    for row in shadow[:20]:
        print("      机场#%d %s (%s) ←被 本地 %s 抢先" % row)
    print("\n  结论：%s" % ("没有非预期的遮蔽，规则层次健康" if not shadow
                          else "上面列出的条目会让后置规则失效，确认是否为有意设计"))


def doctor():
    print("== 内核 ==")
    engine = None
    try:
        engine = api.version()
        print("  meta=%s version=%s" % (engine.get("meta"), engine.get("version")))
    except Exception as exc:
        print("  无法访问控制接口：%s" % exc)

    print("== 分组 ==")
    if engine is None:
        print("  跳过（控制接口不可用）")
    else:
        proxies = api.proxies()
        kinds = {}
        for value in proxies.values():
            kinds[value["type"]] = kinds.get(value["type"], 0) + 1
        print("  " + " | ".join("%s %d 个" % (k, kinds[k])
                                for k in ("Selector", "URLTest", "Fallback") if k in kinds))

    print("== 规则 ==")
    if engine is None:
        print("  跳过（控制接口不可用）")
    else:
        print("  %d 条" % len(api.rules()))
    print("== DNS（公司内网）==")
    _doctor_dns()
    print("== 系统代理 ==")
    _doctor_system_proxy()
    print("== 配置一致性 ==")
    print("  脚本：%s" % platform.script_path())
    print("  生成配置：%s" % platform.generated_config())
    kind, target, _ = platform.control()
    endpoint = target if kind == "unix" else "%s:%s" % target
    print("  控制端点：%s（%s）" % (endpoint, kind))


def _doctor_dns():
    def block_values(text, key):
        out, base = [], None
        for line in text.splitlines():
            if base is None:
                match = re.match(r"^(\s*)" + re.escape(key) + r":\s*$", line)
                if match:
                    base = len(match.group(1))
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip())
            item = re.match(r"^\s+-\s+(\S.*)$", line)
            if item and indent >= base:
                out.append(item.group(1).strip().strip("'\""))
                continue
            break
        return out

    try:
        generated = _read(platform.generated_config())
        merge_raw = _read(platform.merge_path())
    except OSError as exc:
        print("  读不到配置：%s" % exc)
        return

    # 只看未注释的部分：示例写在注释里，不应当作已配置
    merge = "\n".join(line for line in merge_raw.splitlines()
                       if not line.strip().startswith("#"))
    if "dns:" not in merge:
        print("  未配置（使用订阅默认 DNS；需要自定义时参考 clash/Merge.yaml 的示例）")
        return

    want = block_values(merge, "fake-ip-filter")
    have = block_values(generated, "fake-ip-filter")
    checks = [
        ("fake-ip-filter 覆盖 Merge 的全部条目 (%d 个)" % len(want), set(want) <= set(have)),
        ("direct-nameserver: system", "system" in block_values(generated, "direct-nameserver")),
        ("direct-nameserver-follow-policy", "direct-nameserver-follow-policy: true" in generated),
    ]
    ips = sorted(set(re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", merge)))
    checks.append(("nameserver-policy 指定 DNS (%d 个)" % len(ips),
                   all(ip in generated for ip in ips) if ips else True))
    for label, ok in checks:
        print("  %s  %s" % ("OK  " if ok else "缺失", label))


def _doctor_system_proxy():
    """系统代理是否指向 Clash 的混合端口"""
    state = platform.system_proxy()
    if not state:
        print("  读不到系统代理设置（跳过）")
        return
    if not state.get("enabled"):
        print("  未开启（用 TUN 模式或只有部分应用走代理时属正常）")
        return
    expected = platform.mixed_port()
    port = state.get("port")
    ok = port == expected
    print("  %s  已开启，指向 %s:%s（Clash 混合端口 %d）"
          % ("OK  " if ok else "注意", state.get("host", ""), port, expected))


def backup():
    root = platform.config_root()
    dest = os.path.join(root, "backup-" + time.strftime("%Y%m%d-%H%M"))
    os.makedirs(dest, exist_ok=True)
    failed = 0
    for name in sorted(os.listdir(platform.profiles_dir())):
        src = os.path.join(platform.profiles_dir(), name)
        if os.path.isfile(src):
            try:
                shutil.copy2(src, dest)
            except OSError as exc:
                failed += 1
                print("  跳过 %s：%s" % (name, exc))
    for name in ("profiles.yaml", "clash-verge.yaml"):
        src = os.path.join(root, name)
        if os.path.exists(src):
            try:
                shutil.copy2(src, dest)
            except OSError as exc:
                failed += 1
                print("  跳过 %s：%s" % (name, exc))
    print("已备份到：%s%s" % (dest, "" if not failed else "（%d 个文件跳过）" % failed))


# ------------------------------------------------------------------ 同步

def project_root():
    """仓库根目录：环境变量 → 安装时写入的路径 → 从当前目录向上找"""
    env = os.environ.get("CLASH_POOLING_HOME")
    if env:
        return env
    marker = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".project_root")
    if os.path.exists(marker):
        path = _read(marker, encoding="utf-8-sig").strip()
        if path and os.path.isdir(path):
            return path
    cur = os.getcwd()
    for _ in range(6):
        if os.path.exists(os.path.join(cur, "clash", "Script.js")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def sync():
    root = project_root()
    if not root:
        raise SystemExit(
            "找不到项目目录：请在 clash-pooling 仓库里执行 sync，"
            "或用 CLASH_POOLING_HOME 指向仓库路径")
    src_script = os.path.join(root, "clash", "Script.js")
    src_merge = os.path.join(root, "clash", "Merge.yaml")
    local_rules = os.path.join(root, "clash", "local", "rules.local.js")
    local_merge = os.path.join(root, "clash", "local", "Merge.yaml")
    for path in (src_script, src_merge):
        if not os.path.exists(path):
            raise SystemExit("找不到 %s" % path)

    source = _read(src_script)
    try:
        target = _read(platform.script_path())
    except OSError:
        target = ""
    out = manifest.splice_from(source, target)

    if os.path.exists(local_rules):
        body = _read(local_rules).strip()
        if not body:
            print("  提示：clash/local/rules.local.js 为空，按未配置处理")
        elif "LOCAL_RULES_EXTRA" not in body:
            print("  警告：rules.local.js 里没有 LOCAL_RULES_EXTRA 声明，已跳过（否则脚本会引用未定义变量）")
        else:
            injected = manifest.replace_marked(
                out, "// >>> LOCAL-RULES-EXTRA", "// <<< LOCAL-RULES-EXTRA", body)
            if injected is None:
                print("  警告：脚本里没找到 LOCAL-RULES-EXTRA 标记块，本地规则未注入")
            else:
                out = injected
                print("  已注入本地规则：%s" % local_rules)

    _write(platform.script_path(), out)
    print("  已同步 Script.js（保留清单 %d 条）" % len(manifest.parse_manifest(target)))

    if os.path.exists(local_merge) and _read(local_merge).strip():
        shutil.copy2(local_merge, platform.merge_path())
        print("  已同步 Merge.yaml（本地覆盖）")
    else:
        shutil.copy2(src_merge, platform.merge_path())
        print("  已同步 Merge.yaml")
    print("  下一步：退出并重新打开 Clash Verge 使配置生效")
