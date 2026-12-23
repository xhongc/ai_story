#!/usr/bin/env python3
"""Build a deterministic, read-only static index for the Linknow migration audit.

No Django imports, credentials, network requests, or application execution.
JS records are lexical candidates, not a resolved call graph. Python call names
are syntactic; inherited DRF routes and dynamically registered tools need review.
"""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'ai_story/docs/agent-native-audit/evidence'
JS_IMPORT = re.compile(r"\bimport\s+(?:[\s\S]*?\s+from\s+)?['\"]([^'\"]+)['\"]")
JS_REEXPORT = re.compile(r"\bexport\s+(?:\*|\{[^}]*\})\s+from\s+['\"]([^'\"]+)['\"]")
JS_DYNAMIC_IMPORT = re.compile(r"\bimport\(\s*['\"]([^'\"]+)['\"]\s*\)")
JS_SYMBOL = re.compile(r'\b(?:const|let|function|class)\s+([A-Za-z_$][\w$]*)')
HTTP = re.compile(r'\b(api|cacheApi|fetch|client|session|requests|self\._session\(\))\s*(?:\.\s*(get|post|put|patch|delete|request|upload))?\s*\(')
INTERACTION = re.compile(r'\b(on[A-Z][\w]*)\s*=\s*\{')
STORAGE = re.compile(r'\b(localStorage|sessionStorage)\.(getItem|setItem|removeItem)|\b(dispatchEvent|addEventListener|setInterval|MediaRecorder|captureStream)\s*\(')
DB_WRITES = {'create', 'bulk_create', 'bulk_update', 'get_or_create', 'update_or_create', 'save', 'update', 'delete'}


def relative(path):
    return path.relative_to(ROOT).as_posix()


def source_files():
    files = set((ROOT / 'linknow/tapnow-studio/src').rglob('*'))
    files.update((ROOT / 'ai_story/backend/apps').rglob('*.py'))
    files.update((ROOT / 'ai_story/backend/core').rglob('*.py'))
    files.update((ROOT / 'ai_story/backend/config').rglob('*.py'))
    files.update((ROOT / 'ai_story_agent/prompts').rglob('*.md'))
    files.update((ROOT / 'ai_story_agent/.opencode/skills').rglob('*.md'))
    for pattern in ('ai_story/docker-compose*.yml', 'ai_story/backend/scripts/*.sh',
                    'ai_story_agent/*.sh', 'ai_story_agent/Dockerfile', 'ai_story_agent/compose.yaml',
                    'linknow/tapnow-studio/vite.config.js', 'linknow/tapnow-studio/package.json',
                    'linknow/tapnow-studio/index.html', 'linknow/tapnow-studio/studio/index.html',
                    'ai_story/backend/pyproject.toml', 'ai_story_agent/AGENTS.md'):
        files.update(ROOT.glob(pattern))
    return sorted(p for p in files if p.is_file() and p.suffix in {'.py', '.js', '.jsx', '.mjs', '.css', '.html', '.md', '.sh', '.json', '.yml', '.yaml', ''}
                  and not {'__pycache__', 'migrations'} & set(p.parts))


def role(path):
    if '/tests/' in path or '.test.' in path or path.endswith('/tests.py') or '/settings/test' in path:
        return 'test'
    if path.startswith('linknow/'):
        return 'frontend'
    if '/backend/apps/' in path or '/backend/core/' in path:
        return 'backend'
    return 'runtime_configuration'


def js_index(path, content):
    def records(pattern, transform):
        return [dict(line=content.count('\n', 0, m.start()) + 1, **transform(m)) for m in pattern.finditer(content)]

    imports = []
    import_candidates = [dict(item, kind=kind) for pattern, kind in
                         ((JS_IMPORT, 'import'), (JS_REEXPORT, 'reexport'), (JS_DYNAMIC_IMPORT, 'literal_dynamic_import'))
                         for item in records(pattern, lambda m: {'specifier': m[1]})]
    for item in sorted(import_candidates, key=lambda i: i['line']):
        specifier = item['specifier']
        if specifier.startswith('.'):
            target = path.parent / specifier
            candidates = [target, *(Path(str(target) + suffix) for suffix in ('.js', '.jsx', '.mjs')), target / 'index.js', target / 'index.jsx']
            item['resolved'] = next((relative(p.resolve()) for p in candidates if p.is_file()), None)
        imports.append(item)
    return {
        'path': relative(path), 'imports': imports,
        'symbols': records(JS_SYMBOL, lambda m: {'name': m[1]}),
        'http_candidates': records(HTTP, lambda m: {'client': m[1], 'method': m[2] or ('fetch' if m[1] == 'fetch' else 'call')}),
        'interaction_candidates': records(INTERACTION, lambda m: {'attribute': m[1]}),
        'storage_and_event_candidates': records(STORAGE, lambda m: {'kind': m[0].rstrip('(').strip()}),
    }


def python_index(path, content):
    tree = ast.parse(content, filename=str(path))
    symbols, routes, imports, writes = [], [], [], []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.stack = []

        def visit_ClassDef(self, node):
            symbols.append({'name': '.'.join([*self.stack, node.name]), 'line': node.lineno,
                            'end_line': node.end_lineno, 'kind': 'class',
                            'bases': [ast.unparse(b) for b in node.bases]})
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_FunctionDef(self, node):
            name = '.'.join([*self.stack, node.name])
            # Skip nested definitions when collecting this function's own calls.
            calls = []
            def walk(current):
                for child in ast.iter_child_nodes(current):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    if isinstance(child, ast.Call):
                        calls.append({'line': child.lineno, 'target': ast.unparse(child.func)})
                    walk(child)
            walk(node)
            symbols.append({'name': name, 'line': node.lineno, 'end_line': node.end_lineno,
                            'kind': 'function', 'decorators': [ast.unparse(d) for d in node.decorator_list],
                            'calls': calls})
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ImportFrom(self, node):
            imports.append({'line': node.lineno, 'module': '.' * node.level + (node.module or ''),
                            'names': [{'name': n.name, 'alias': n.asname} for n in node.names]})

        def visit_Call(self, node):
            name = ast.unparse(node.func)
            if name in {'path', 're_path'} or name.endswith('.register') and path.name == 'urls.py':
                routes.append({'line': node.lineno, 'expression': ast.unparse(node)})
            if isinstance(node.func, ast.Attribute) and node.func.attr in DB_WRITES:
                writes.append({'line': node.lineno, 'owner': '.'.join(self.stack), 'target': name,
                               'classification': 'syntactic_candidate_not_proven_database_write'})
            self.generic_visit(node)

    Visitor().visit(tree)
    return {'path': relative(path), 'imports': imports, 'symbols': symbols,
            'route_declarations': routes, 'write_candidates': writes}


def tool_index():
    """Expand literal finite loops containing tool-name dictionaries, without eval."""
    result = []

    def value(node, env):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return env.get(node.id)
        if isinstance(node, ast.Dict):
            # Tool properties are irrelevant to extracting names from loop rows.
            return None
        if isinstance(node, (ast.List, ast.Tuple)):
            return [value(n, env) for n in node.elts]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return value(node.left, env) + value(node.right, env)
        if isinstance(node, ast.JoinedStr):
            return ''.join(str(value(n.value, env)) if isinstance(n, ast.FormattedValue) else n.value for n in node.values)
        raise ValueError('Not a supported literal expression')

    def bind(target, item, env):
        if isinstance(target, ast.Name):
            env[target.id] = item
        elif isinstance(target, (ast.Tuple, ast.List)):
            for child, v in zip(target.elts, item):
                bind(child, v, env)

    def walk(node, env, path):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.For):
            try:
                values = value(node.iter, env)
            except (ValueError, KeyError, TypeError):
                return
            for item in values:
                scoped = dict(env)
                bind(node.target, item, scoped)
                for child in node.body:
                    walk(child, scoped, path)
            return
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == 'name':
                    try:
                        name = value(v, env)
                        if isinstance(name, str) and '.' in name:
                            result.append({'name': name, 'path': relative(path), 'line': v.lineno})
                    except (ValueError, KeyError, TypeError):
                        pass
        for child in ast.iter_child_nodes(node):
            walk(child, env, path)

    for path in sorted((ROOT / 'ai_story/backend/apps/mcp/toolsets').glob('*.py')):
        walk(ast.parse(path.read_text(encoding='utf-8')), {}, path)
    return result


def endpoint_index(backend):
    """Expand app mounts, router registrations and DRF action declarations.

    Reports structural candidates, not live Django URL resolution. Permission,
    allowed-method overrides and inherited mixin behavior still require review.
    """
    modules = {e['path'].removeprefix('ai_story/backend/').removesuffix('.py').replace('/', '.'): e for e in backend}
    endpoints = []

    def target(module, name):
        entry = modules.get(module)
        if not entry:
            return None, None
        if '.' in name:
            namespace, remainder = name.split('.', 1)
            for imported in entry['imports']:
                for item in imported['names']:
                    if (item['alias'] or item['name']) == namespace:
                        origin = imported['module']
                        if origin.startswith('.'):
                            dots = len(origin) - len(origin.lstrip('.'))
                            origin = '.'.join(module.split('.')[:-dots]) + '.' + origin.lstrip('.')
                        return target(origin + '.' + item['name'], remainder)
        local = next((s for s in entry['symbols'] if s['kind'] == 'class' and s['name'] == name), None)
        if local:
            return entry, local
        for imported in entry['imports']:
            for item in imported['names']:
                if (item['alias'] or item['name']) != name:
                    continue
                origin = imported['module']
                if origin.startswith('.'):
                    dots = len(origin) - len(origin.lstrip('.'))
                    origin = '.'.join(module.split('.')[:-dots]) + '.' + origin.lstrip('.')
                return target(origin, item['name'])
        return None, None

    def add(prefix, name, entry, cls, route_line, router=False):
        if not entry or not cls:
            return
        methods = [s for s in entry['symbols'] if s['kind'] == 'function' and
                   s['name'].startswith(cls['name'] + '.') and s['name'].count('.') == 1]
        base = {'path': entry['path'], 'view': cls['name'], 'view_line': cls['line'], 'route_line': route_line}
        if router:
            collection = prefix + (name.strip('/') + '/' if name.strip('/') else '')
            bases = cls['bases']
            if any(b.endswith('ModelViewSet') and not b.endswith('ReadOnlyModelViewSet') for b in bases):
                inherited = [('GET', '', 'list'), ('POST', '', 'create'), ('GET', '{pk}/', 'retrieve'),
                             ('PUT', '{pk}/', 'update'), ('PATCH', '{pk}/', 'partial_update'), ('DELETE', '{pk}/', 'destroy')]
            elif any(b.endswith('ReadOnlyModelViewSet') for b in bases):
                inherited = [('GET', '', 'list'), ('GET', '{pk}/', 'retrieve')]
            else:
                inherited = [(verb, suffix, method) for verb, suffix, method in
                             [('GET', '', 'list'), ('POST', '', 'create'), ('GET', '{pk}/', 'retrieve')]
                             if any(s['name'].endswith('.' + method) for s in methods)]
            for verb, suffix, method in inherited:
                own = next((s for s in methods if s['name'].endswith('.' + method)), None)
                endpoints.append({**base, 'method': verb, 'url': collection + suffix,
                                  'handler': method, 'handler_line': own['line'] if own else None,
                                  'kind': 'router_crud_candidate'})
            for method in methods:
                for decorator in method['decorators']:
                    if not decorator.startswith('action('):
                        continue
                    dec = ast.parse(decorator, mode='eval').body
                    options = {k.arg: ast.literal_eval(k.value) for k in dec.keywords
                               if k.arg in {'detail', 'methods', 'url_path'}}
                    suffix = options.get('url_path', method['name'].split('.')[-1])
                    url = collection + ('{pk}/' if options.get('detail') else '') + suffix + '/'
                    for verb in options.get('methods', ['get']):
                        endpoints.append({**base, 'method': verb.upper(), 'url': url,
                                          'handler': method['name'], 'handler_line': method['line'], 'kind': 'router_action'})
        else:
            for method in methods:
                verb = method['name'].split('.')[-1]
                if verb in {'get', 'post', 'put', 'patch', 'delete', 'head', 'options'}:
                    endpoints.append({**base, 'method': verb.upper(), 'url': prefix + name,
                                      'handler': method['name'], 'handler_line': method['line'], 'kind': 'explicit_path'})

    def visit(module, prefix):
        entry = modules.get(module)
        if not entry:
            return
        router_mounts = {}
        for declaration in entry['route_declarations']:
            candidate = ast.parse(declaration['expression'], mode='eval').body
            if (isinstance(candidate.func, ast.Name) and candidate.func.id == 'path'
                    and len(candidate.args) > 1 and isinstance(candidate.args[0], ast.Constant)
                    and isinstance(candidate.args[1], ast.Call)):
                included = candidate.args[1]
                if (isinstance(included.func, ast.Name) and included.func.id == 'include'
                        and included.args and isinstance(included.args[0], ast.Attribute)
                        and included.args[0].attr == 'urls'):
                    router_mounts[ast.unparse(included.args[0].value)] = prefix + candidate.args[0].value
        for route in entry['route_declarations']:
            node = ast.parse(route['expression'], mode='eval').body
            if not node.args or not isinstance(node.args[0], ast.Constant):
                continue
            name = node.args[0].value
            if not isinstance(name, str):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr == 'register':
                view = ast.unparse(node.args[1])
                resolved, cls = target(module, view)
                mount = router_mounts.get(ast.unparse(node.func.value), prefix)
                add(mount, name, resolved, cls, route['line'], router=True)
            elif len(node.args) > 1 and isinstance(node.args[1], ast.Call):
                call = node.args[1]
                if isinstance(call.func, ast.Name) and call.func.id == 'include':
                    if call.args and isinstance(call.args[0], ast.Constant):
                        visit(call.args[0].value, prefix + name)
                elif isinstance(call.func, ast.Attribute) and call.func.attr == 'as_view':
                    resolved, cls = target(module, ast.unparse(call.func.value))
                    if resolved and cls:
                        add(prefix, name, resolved, cls, route['line'])
                    else:
                        endpoints.append({'path': entry['path'], 'view': ast.unparse(call.func.value),
                                          'route_line': route['line'], 'url': prefix + name,
                                          'method': 'UNRESOLVED', 'kind': 'external_or_unresolved_view'})

    visit('config.urls', '/')
    return endpoints


def build():
    manifest, frontend, backend, tests = [], [], [], []
    for path in source_files():
        content = path.read_text(encoding='utf-8')
        name = relative(path)
        item_role = role(name)
        manifest.append({'path': name, 'role': item_role, 'lines': len(content.splitlines()),
                         'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        if item_role == 'test':
            tests.append({'path': name, 'test_names': re.findall(r'\bdef\s+(test_\w+)|\btest\(\s*[\'\"]([^\'\"]+)', content)})
        elif path.suffix in {'.js', '.jsx', '.mjs'}:
            frontend.append(js_index(path, content))
        elif path.suffix == '.py':
            backend.append(python_index(path, content))
    routes = [{'path': entry['path'], **route} for entry in backend for route in entry['route_declarations']]
    modules = {entry['path']: entry for entry in frontend}
    for entry in frontend:
        entry['imported_by'] = sorted(other['path'] for other in frontend
                                      if any(i.get('resolved') == entry['path'] for i in other['imports']))
    reachable = set()
    def visit(name):
        if name in reachable or name not in modules:
            return
        reachable.add(name)
        for imported in modules[name]['imports']:
            visit(imported.get('resolved'))
    for name in ('linknow/tapnow-studio/src/main.jsx', 'linknow/tapnow-studio/src/landing/account.js'):
        visit(name)
    for entry in frontend:
        entry['reachable_by_static_import_from_html_entry'] = entry['path'] in reachable
    tools = tool_index()
    endpoints = endpoint_index(backend)
    summary = {'scope': 'Linknow src + shared Django backend + checked-in runtime configuration; excludes Vue, migrations, dist, dependencies, secrets and runtime data',
               'method': 'Python AST and JS lexical candidates; manual chain review is in sibling Markdown documents; no runtime claims',
               'counts': {'source_files': len(manifest), 'frontend_modules': len(frontend),
                          'backend_modules': len(backend), 'test_files': len(tests),
                          'route_declarations': len(routes),
                          'mcp_tool_names': len(tools),
                          'backend_endpoint_candidates': len(endpoints),
                          'frontend_statically_reachable_modules': len(reachable),
                          'ui_interaction_candidates': sum(len(e['interaction_candidates']) for e in frontend)},
               'limitations': ['JS comments/strings may produce lexical candidates; no JS AST or closure resolution.',
                               'DRF inherited CRUD routes are implicit; router registrations and custom action decorators are indexed separately.',
                               'Calls are syntactic, not a proof of reachability, permissions or runtime behavior.',
                               'Tool definitions built in loops need manual expansion; no backend application code is executed.',
                               'Test names indicate presence only, never successful execution.',
                               'Source hashes fingerprint selected current workspace files, including pre-existing uncommitted changes.']}
    return {'summary.json': summary, 'source-manifest.json': manifest, 'frontend-index.json': frontend,
            'backend-index.json': backend, 'routes.json': routes, 'endpoints.json': endpoints,
            'mcp-tools.json': tools, 'test-index.json': tests}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Fail if the committed static evidence differs from current sources')
    args = parser.parse_args()
    artifacts = build()
    mismatches = []
    for filename, value in artifacts.items():
        body = json.dumps(value, ensure_ascii=False, indent=2) + '\n'
        target = OUT / filename
        if args.check:
            if not target.exists() or target.read_text(encoding='utf-8') != body:
                mismatches.append(filename)
        else:
            OUT.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding='utf-8')
    print(json.dumps(artifacts['summary.json']['counts'], ensure_ascii=False))
    if mismatches:
        raise SystemExit('Static evidence is stale: ' + ', '.join(mismatches))
    print('Static evidence matches current sources.' if args.check else 'Static evidence generated; manual conclusions require review.')


if __name__ == '__main__':
    main()
