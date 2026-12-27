"""Check current templates, protected routes and changes to known classifications."""
from pathlib import Path
from itertools import combinations
from ipaddress import collapse_addresses, ip_address, ip_network
import argparse
import fnmatch
import json
import os
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--data-root', type=Path, default=ROOT)
parser.add_argument('--audit-output', type=Path, default=ROOT / 'routing-audit.json')
parser.add_argument('--accept-routing-changes', action='store_true')
args = parser.parse_args()
RULE_ROOT = args.data_root / 'rules'
PERSONAL = {'polymarket', 'personal-sites'}

def lines(path):
    return [s.strip() for s in path.read_text(encoding='utf-8-sig').splitlines()
            if s.strip() and not s.lstrip().startswith('#')]

def template_rules(path):
    text = path.read_text(encoding='utf-8')
    block = text.split('\nrules:\n', 1)[1]
    return [json.loads(s.strip()[2:]) for s in block.splitlines() if s.strip().startswith('- ')]

files = sorted((ROOT / 'templates').glob('*_v3.yaml'))
assert len(files) == 2, 'Exactly two stable templates required'
group_blocks = [p.read_text(encoding='utf-8').split('\nproxy-groups:\n', 1)[1].split('\nrule-providers:\n', 1)[0]
                for p in files]
assert group_blocks[0] == group_blocks[1], 'Template group definitions differ; update both templates together'
group_entries = re.findall(r'^  - name: ([^\n]+)\n(.*?)(?=^  - name: |\Z)', group_blocks[0], re.MULTILINE | re.DOTALL)
assert len(group_entries) == 16 and len({json.loads(name) for name, _ in group_entries}) == 16, 'Expected 16 unique groups'
for name, body in group_entries:
    name = json.loads(name)
    members = re.findall(r'^      - (.+)$', body, re.MULTILINE)
    members = [json.loads(member) for member in members]
    if '    type: "select"' in body and name != '🎯 节点选择':
        assert members[0] == '🎯 节点选择', f'Service selector must default to global selection: {name}'
    if name == '⚡ 自动选择':
        assert members == ['__PROXY_NODES__'], 'Automatic selection must only include real nodes; avoid selection cycles'
        assert '    expected-status: "204"' in body.splitlines(), 'Automatic selection must require HTTP 204 for the connectivity probe'
routes = template_rules(files[0])
assert routes == template_rules(files[1]), 'Template routing differs'
assert routes[-1] == 'MATCH,🧭 兜底', 'Final fallback changed'
order = [(r.split(',')[1], r.split(',')[2]) for r in routes if r.startswith('RULE-SET,')]
assert order[0:2] == [('polymarket', '🧩 自定义1'), ('personal-sites', '🔖 自定义2')]
assert dict(order).get('googlefcm-ip') == '🌐 Google', 'FCM IPs must follow 🌐 Google'
play_route = 'DOMAIN,services.googleapis.cn,🌐 Google'
assert routes.index('RULE-SET,personal-sites,🔖 自定义2') < routes.index(play_route) < routes.index('RULE-SET,domestic,DIRECT'), 'Play exception must follow personal policies and precede domestic'

# Protect scoped Play DNS without redirecting the entire 🌐 Google/📺 YouTube set.
# Templates use a deliberately simple quoted YAML structure; no YAML dependency.
play_dns = ['services.googleapis.cn', 'clientservices.googleapis.com',
            'play.googleapis.com', 'play.google.com', 'play-lh.googleusercontent.com',
            '+.xn--ngstr-lra8j.com', '+.gvt1.com']
direct_probe_dns = ['+.msftconnecttest.com', '+.msftncsi.com', 'captive.apple.com']
for file in files:
    text = file.read_text(encoding='utf-8')
    block = text.split('\n  nameserver-policy:\n', 1)[1].split('\nproxies:', 1)[0]
    assert block.index('"rule-set:polymarket"') < block.index('"rule-set:personal-sites"') < block.index('"rule-set:domestic"'), f'Personal DNS priority changed: {file.name}'
    for host in play_dns:
        policy = re.search(r'^    ' + re.escape(json.dumps(host)) + r':\n((?:      - .+\n)+)', block, re.MULTILINE)
        assert policy, f'Missing Play DNS policy: {file.name}: {host}'
        resolvers = [json.loads(line.strip()[2:]) for line in policy.group(1).splitlines()]
        assert resolvers == ['https://1.1.1.1/dns-query#🌐 Google', 'https://8.8.8.8/dns-query#🌐 Google'], f'Play DNS must follow 🌐 Google: {file.name}: {host}'
    for host in direct_probe_dns:
        policy = re.search(r'^    ' + re.escape(json.dumps(host)) + r':\n((?:      - .+\n)+)', block, re.MULTILINE)
        assert policy, f'Missing connectivity probe DNS policy: {file.name}: {host}'
        resolvers = [json.loads(line.strip()[2:]) for line in policy.group(1).splitlines()]
        assert resolvers == ['https://dns.alidns.com/dns-query#DIRECT', 'https://doh.pub/dns-query#DIRECT'], f'Connectivity probe DNS must stay DIRECT: {file.name}: {host}'

clash_dns = (ROOT / 'templates' / 'DailyClash_v3.yaml').read_text(encoding='utf-8').split('\ndns:\n', 1)[1].split('\n  default-nameserver:\n', 1)[0]
assert '  fake-ip-filter-mode: "rule"' in clash_dns.splitlines(), 'DailyClash_v3 must use rule fake-ip-filter-mode'
filter_rules = [json.loads(s.strip()[2:]) for s in clash_dns.split('\n  fake-ip-filter:\n', 1)[1].splitlines() if s.strip().startswith('- ')]
for high_rule in ('RULE-SET,polymarket,fake-ip', 'RULE-SET,personal-sites,fake-ip', 'DOMAIN,services.googleapis.cn,fake-ip'):
    assert filter_rules.index(high_rule) < filter_rules.index('RULE-SET,domestic,real-ip'), f'Fake-IP exception must precede domestic real-ip: {high_rule}'
assert filter_rules[-1] == 'MATCH,fake-ip', 'Fake-IP filter must end with MATCH,fake-ip'

policy = json.loads((ROOT / 'policy.json').read_text(encoding='utf-8'))
marker_pattern = re.compile(policy['attribution_marker_pattern'])
patterns = {}
for name, _ in order:
    if name.endswith('-ip'): continue
    path = ROOT / 'rules' / f'{name}.list' if name in PERSONAL else RULE_ROOT / 'compat' / f'{name}.list'
    exact, suffix, wildcard = set(), set(), []
    for rule in lines(path):
        kind, domain = rule.split(',')
        domain = domain.lower()
        if name not in PERSONAL:
            assert domain != policy['attribution_marker'].lower() and not marker_pattern.fullmatch(domain), f'Upstream attribution marker leaked into {name}: {rule}'
        if kind == 'DOMAIN': exact.add(domain)
        elif kind == 'DOMAIN-SUFFIX': suffix.add(domain)
        elif kind == 'DOMAIN-WILDCARD' and name not in PERSONAL: wildcard.append(domain)
        else: raise ValueError(f'Unexpected domain rule: {name}: {rule}')
    patterns[name] = (exact, suffix, wildcard)

def hit(domain, name):
    exact, suffix, wildcard = patterns[name]
    parts = domain.lower().strip('.').split('.')
    return domain in exact or any('.'.join(parts[i:]) in suffix for i in range(len(parts))) or any(
        fnmatch.fnmatchcase(domain, p) for p in wildcard)

def route(domain):
    domain = domain.lower().strip('.')
    matched = []
    for rule in routes:
        fields = rule.split(',')
        kind = fields[0]
        if kind == 'RULE-SET' and fields[1] in patterns and hit(domain, fields[1]):
            matched.append((fields[1], fields[2]))
        elif kind in ['DOMAIN', 'DOMAIN-SUFFIX', 'DOMAIN-WILDCARD']:
            pattern = fields[1].lower()
            matches = (domain == pattern) if kind == 'DOMAIN' else (
                domain == pattern or domain.endswith('.' + pattern)) if kind == 'DOMAIN-SUFFIX' else fnmatch.fnmatchcase(domain, pattern)
            if matches: matched.append(('inline:' + pattern, fields[2]))
    return (matched[0][1] if matched else '🧭 兜底'), matched

checks = json.loads((ROOT / 'checks.json').read_text(encoding='utf-8'))
failed = [{'domain': host, 'expected': expected, 'actual': route(host)[0]}
          for host, expected in checks.items() if route(host)[0] != expected]
assert not failed, f'Protected routes changed: {json.dumps(failed, ensure_ascii=False)}'

# Audit overseas roots and representative suffix children, plus personal/protected hosts.
# This is a finite regression corpus, not a proof over all possible future domains.
candidates = set(checks)
for rule in routes:
    fields = rule.split(',')
    if fields[0] in ['DOMAIN', 'DOMAIN-SUFFIX']:
        candidates.add(fields[1].lower())
        if fields[0] == 'DOMAIN-SUFFIX': candidates.add('probe.' + fields[1].lower())
for name, policy in order:
    if name not in patterns or policy == 'DIRECT': continue
    exact, suffix, _ = patterns[name]
    candidates.update(exact)
    candidates.update(suffix)
    candidates.update('probe.' + d for d in suffix)
winners, pairs, overlaps = {}, set(), []
for host in sorted(candidates):
    winner, matched = route(host)
    winners[host] = winner
    groups = sorted({policy for _, policy in matched if policy != 'DIRECT'})
    if winner != 'DIRECT' and len(groups) > 1:
        pairs.update(combinations(groups, 2))
        overlaps.append({'domain': host, 'winner': winner, 'groups': groups})

baseline_path = ROOT / 'routing-audit.json'
if baseline_path.exists() and not args.accept_routing_changes:
    baseline = json.loads(baseline_path.read_text(encoding='utf-8'))
    changes = [{'domain': host, 'old': old, 'new': route(host)[0]}
               for host, old in baseline['domain_winners'].items()
               if route(host)[0] != old and route(host)[0] not in ['🧩 自定义1', '🔖 自定义2']]
    new_pairs = pairs - {tuple(p) for p in baseline['allowed_group_pairs']}
    assert not changes, f'Known classifications changed; update held: {json.dumps(changes[:30], ensure_ascii=False)}'
    assert not new_pairs, f'New cross-group overlaps; update held: {sorted(new_pairs)}'
elif not args.accept_routing_changes:
    raise RuntimeError('Routing baseline missing; initialize it explicitly after review')

core = os.environ['MIHOMO_BINARY']
with tempfile.TemporaryDirectory(prefix='mmw-check-') as temp:
    home = Path(temp)
    # A domain regression cannot detect a changed or truncated IP provider.
    classical_networks = []
    for rule in lines(RULE_ROOT / 'compat' / 'cn-ip.list'):
        kind, cidr = rule.split(',')
        network = ip_network(cidr)
        assert kind == ('IP-CIDR' if network.version == 4 else 'IP-CIDR6'), f'Invalid cn-ip rule: {rule}'
        classical_networks.append(network)
    dump = home / 'cn-ip.txt'
    subprocess.run([core, 'convert-ruleset', 'ipcidr', 'mrs', str(RULE_ROOT / 'mihomo' / 'cn-ip.mrs'), str(dump)], check=True)
    mrs_networks = [ip_network(cidr) for cidr in lines(dump)]
    for version in (4, 6):
        classical = list(collapse_addresses(n for n in classical_networks if n.version == version))
        mrs = list(collapse_addresses(n for n in mrs_networks if n.version == version))
        assert classical == mrs, f'cn-ip IPv{version} coverage differs between MRS and classical'

    # Include mainland access networks as well as public DNS (USTC mirror and China Telecom).
    mainland = ('223.5.5.5', '119.29.29.29', '114.114.114.114', '2400:3200::1', '2402:4e00::',
                '2001:da8:d800:95::110', '240e:93c:208:4::29')
    outside_mainland = ('8.8.8.8', '1.1.1.1', '2001:4860:4860::8888', '2606:4700:4700::1111',
                        '91.108.4.1', '108.177.125.188', '1.34.0.0', '168.95.1.1', '2001:de4::101')
    for expected, samples in ((True, mainland), (False, outside_mainland)):
        for sample in samples:
            address = ip_address(sample)
            assert any(address in n for n in classical_networks) == expected, f'Unexpected cn-ip membership: {sample}'

    for file in files:
        text = file.read_text(encoding='utf-8')
        text = text.replace('proxies: null', 'proxies:\n  - name: "验证节点"\n    type: socks5\n    server: 127.0.0.1\n    port: 49198')
        text = text.replace('__PROXY_NODES__', '验证节点').replace('include-all-proxies: true', 'include-all-proxies: false')
        text = text.replace('type: "http"', 'type: "file"')
        def local_path(match):
            filename = Path(json.loads(match.group(1))).name
            name = Path(filename).stem
            if name in PERSONAL: path = ROOT / 'rules' / filename
            elif filename.endswith('.mrs'): path = RULE_ROOT / 'mihomo' / filename
            else: path = RULE_ROOT / 'compat' / filename
            assert path.exists(), path
            local = home / 'rules' / filename
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(path.read_bytes())
            return '    path: ' + json.dumps(str(local), ensure_ascii=False)
        text = re.sub(r'^    path: (.+)$', local_path, text, flags=re.MULTILINE)
        expanded = home / file.name
        expanded.write_text(text, encoding='utf-8')
        result = subprocess.run([core, '-t', '-d', str(home), '-f', str(expanded)], capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(f'Mihomo rejected {file.name}: {result.stdout}\n{result.stderr}')

report = {'protected_checks': len(checks), 'domain_winners': winners,
          'allowed_group_pairs': sorted([list(p) for p in pairs]),
          'overlap_count': len(overlaps), 'overlap_examples': overlaps[:30],
          'limits': 'Finite roots/subdomain regression; new dependencies still need connection logs.'}
args.audit_output.parent.mkdir(parents=True, exist_ok=True)
args.audit_output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(f'{len(checks)} protected routes, {len(winners)} audit hosts, {len(mainland) + len(outside_mainland)} cn-ip checks, both Mihomo templates passed.')
