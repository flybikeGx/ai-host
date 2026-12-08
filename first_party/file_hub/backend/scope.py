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
    'file_spaces': 'read', 'file_list': 'read', 'file_stat': 'read', 'file_get': 'read',
    'file_download_url': 'read', 'file_upload_status': 'read',
    'file_put': 'write', 'file_move': 'write', 'file_delete': 'write',
    'file_upload_start': 'write', 'file_upload_chunk': 'write',
    'file_upload_commit': 'write', 'file_upload_abort': 'write',
}
# Human API permission → namespace right it needs (fine-grained permission is
# still checked in the space's own domain).
PERMISSION_RIGHTS = {'file.read': 'read', 'file.write': 'write', 'file.delete': 'write',
                     'quota.manage': 'manage'}


def sync(config, store=None):
    """Assign legacy spaces to the default domain and give each domain a space."""
    from .filehub import FileHub
    store = store or FileHub(config)
    control = ns.control_store(config)
    store.assign_namespaces(ns.default_domain_id(control))
    return store.ensure_namespace_spaces(ns.registry(control))


def mode(config):
    return ns.enforcement(config, PACKAGE)


def _deny(error: ns.NamespaceError) -> FileHubError:
    return FileHubError(str(error), error.status, error.code)


def object_namespace(store, tool, args):
    if tool in ('file_list', 'file_put', 'file_upload_start') or (tool == 'file_stat' and args.get('space')):
        return store.namespace_of(space=args.get('space'))
    if args.get('upload_id'):
        return store.namespace_of(upload_id=args['upload_id'])
    if args.get('file_id'):
        return store.namespace_of(file_id=args['file_id'])
    return None


def check_tool(config, store, grant, tool, args):
    """Authorize one MCP tool call against the grant's namespace view."""
    if tool == 'file_spaces' or grant.get('admin_session'):
        return
    view = grant.get('view')
    current = mode(config)
    if view is None:
        if current == 'enforce' and grant.get('actor_kind', 'agent') == 'agent':
            raise FileHubError('授权缺少命名空间视图', 403, 'namespace_forbidden')
        return
    namespace = object_namespace(store, tool, args)
    if namespace is None:
        return  # unknown object: the store answers 404 itself
    right = TOOL_RIGHTS.get(tool, 'write')
    try:
        allowed = ns.check(view, namespace, right, mode=current)
    except ns.NamespaceError as error:
        raise _deny(error) from None
    if not allowed:
        store.audit_event('namespace.shadow_deny', grant.get('actor', 'agent'), grant.get('actor_kind', 'agent'),
                          None, namespace, {'tool': tool, 'right': right, 'namespace_id': namespace})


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
