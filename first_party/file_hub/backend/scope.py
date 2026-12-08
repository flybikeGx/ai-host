"""Namespace enforcement for the File Hub (docs/McpNamespaceDesign.md §5.1).

Spaces belong to one domain namespace. Agents carry the platform-computed view
inside their grant; people are checked against their governance permissions
in the space's domain. ``[namespaces] enforce`` decides whether a denial is
raised or only audited (shadow mode).
"""
from __future__ import annotations

from agent_base import namespaces as ns

from .filehub import FileHubError

PACKAGE = 'file-hub'
TOOL_RIGHTS = {
    'file_domains': 'read', 'file_list': 'read', 'file_stat': 'read', 'file_get': 'read',
    'file_download_url': 'read', 'file_upload_status': 'read',
    'file_put': 'write', 'file_move': 'write', 'file_delete': 'write', 'file_mkdir': 'write',
    'file_copy': 'write', 'file_upload_start': 'write', 'file_upload_chunk': 'write',
    'file_upload_commit': 'write', 'file_upload_abort': 'write',
}
# Human API permission → namespace right it needs (fine-grained permission is
# still checked in the space's own domain).
PERMISSION_RIGHTS = {'file.read': 'read', 'file.write': 'write', 'file.delete': 'write',
                     'quota.manage': 'manage'}


def sync(config, store=None):
    """Assign legacy spaces to the default domain, give each domain one space
    and fold any extra space of a domain into a folder of that domain's space."""
    from .filehub import FileHub
    store = store or FileHub(config)
    control = ns.control_store(config)
    store.assign_namespaces(ns.default_domain_id(control))
    current = ns.registry(control)
    created = store.ensure_namespace_spaces(current)
    store.consolidate_spaces(current)
    return created


def mode(config):
    return ns.enforcement(config, PACKAGE)


def _deny(error: ns.NamespaceError) -> FileHubError:
    return FileHubError(str(error), error.status, error.code)


def domains(config):
    """Domain namespaces (the platform namespace owns no files)."""
    return ns.registry(ns.control_store(config), platform_namespace=False)['namespaces']


def resolve_domain(config, value):
    """Domain id for a domain id or code; unknown domains are 404."""
    if isinstance(value, str) and value:
        for item in domains(config):
            if value in (item['id'], item['code']):
                return item['id']
    raise FileHubError('域不存在或不可见', 404, 'namespace_not_found')


def default_domain(config):
    try:
        return ns.default_domain_id(ns.control_store(config))
    except Exception:  # noqa: BLE001 - a store without governance has no domains
        return None


def locate(config, grant, args, *, key='domain', write=False):
    """Space selector for an Agent call: explicit domain, legacy space, or home.

    Admin Agents have no home domain; their writes must name one so nothing
    lands in the default domain by accident (design §3).
    """
    if args.get(key):
        return resolve_domain(config, args[key])
    if key == 'domain' and args.get('space'):
        return args['space']
    view = grant.get('view') or {}
    if view.get('home'):
        return view['home']
    if write and view.get('namespaces'):
        raise FileHubError('请用 domain 参数指明要写入的域', 400, 'domain_required')
    return default_domain(config) or 'default'


def authorize(config, store, grant, namespace, right, tool):
    """Check one Agent call against the grant's namespace view."""
    if grant.get('admin_session') or namespace is None:
        return
    view = grant.get('view')
    current = mode(config)
    if view is None:
        if current == 'enforce' and grant.get('actor_kind', 'agent') == 'agent':
            raise FileHubError('授权缺少命名空间视图', 403, 'namespace_forbidden')
        return
    try:
        allowed = ns.check(view, namespace, right, mode=current)
    except ns.NamespaceError as error:
        raise _deny(error) from None
    if not allowed:
        store.audit_event('namespace.shadow_deny', grant.get('actor', 'agent'), grant.get('actor_kind', 'agent'),
                          None, namespace, {'tool': tool, 'right': right, 'namespace_id': namespace})


def visible_domains(config, view):
    """Domains an Agent may use, with its rights there (shadow mode lists all)."""
    namespaces = (view or {}).get('namespaces', {})
    enforce = mode(config) == 'enforce'
    result = []
    for item in domains(config):
        rights = namespaces.get(item['id'])
        if rights is None and enforce and view is not None:
            continue
        result.append({**item, 'rights': list(rights or []), 'home': item['id'] == (view or {}).get('home')})
    return result


def visible_spaces(config, view, spaces):
    """Spaces an Agent may list; shadow mode keeps the legacy full list."""
    if view is None or mode(config) != 'enforce':
        return spaces
    return [row for row in spaces if row.get('namespace_id') in view.get('namespaces', {})]


# -- people ---------------------------------------------------------------- #
class Person:
    """A governance account's per-domain permissions for namespace checks."""

    def __init__(self, config, user_id):
        control = ns.control_store(config)
        self.platform_admin = ns._platform_admin(control, user_id)
        self.domains = ns.user_domain_permissions(control, user_id)

    def allows(self, namespace, permission):
        if self.platform_admin:
            return True
        if namespace == ns.PLATFORM:
            return PERMISSION_RIGHTS.get(permission) == 'read'
        permissions = self.domains.get(namespace)
        if permissions is None:
            return False
        # Membership grants read (design decision 1); everything else needs the
        # governance permission in that domain.
        return permission == 'file.read' or permission in permissions

    def rights(self, namespace):
        return {'can_read': self.allows(namespace, 'file.read'),
                'can_write': self.allows(namespace, 'file.write'),
                'can_delete': self.allows(namespace, 'file.delete'),
                'can_manage_quota': self.allows(namespace, 'quota.manage')}


def check_person(config, store, person, permission, namespace, actor):
    if person is None or namespace is None or person.allows(namespace, permission):
        return
    if mode(config) == 'enforce':
        if namespace not in person.domains and namespace != ns.PLATFORM:
            raise FileHubError('命名空间不存在或不可见', 404, 'namespace_not_found')
        raise FileHubError(f'缺少该域的权限：{permission}', 403, 'namespace_forbidden')
    store.audit_event('namespace.shadow_deny', actor, 'human', None, namespace,
                      {'permission': permission, 'namespace_id': namespace})
