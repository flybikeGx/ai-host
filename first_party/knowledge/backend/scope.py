"""Namespace enforcement for the knowledge base (docs/McpNamespaceDesign.md §5.2).

A knowledge project belongs to one domain namespace. Agent grants keep their
per-actor binding, but every issued grant is intersected with the
platform-computed view: projects are readable only if their domain is readable
in the view, and submittable only if it is writable. The Default Agent's scope
is computed per turn from the conversation domain instead of a global list.
People are checked against their governance permissions in the project's
domain. ``[namespaces] enforce`` decides whether a narrowing is applied or only
audited (shadow mode).
"""
from __future__ import annotations

from agent_base import namespaces as ns

from .knowledge import KnowledgeError

PACKAGE = 'knowledge'


def mode(config):
    return ns.enforcement(config, PACKAGE)


def sync(config, store):
    """Assign projects that predate namespaces to the default domain."""
    return store.assign_domains(ns.default_domain_id(ns.control_store(config)))


def view_for_actor(config, actor, source=None):
    source = source or {}
    principal = ns.principal_for_actor(config, actor, turn_id=source.get('turn_id'),
                                       run_id=source.get('run_id'))
    return ns.view_for(ns.control_store(config), principal, ns.policy_for(config, PACKAGE))


def narrow(config, store, definition, actor, source=None):
    """Intersect one grant definition with the actor's view (or audit, in shadow)."""
    sync(config, store)
    view = view_for_actor(config, actor, source)
    domains = store.project_domains()
    rights = view['namespaces']

    def allowed(project, right):
        return right in rights.get(domains.get(project), ())

    reads = list(definition.get('read_namespace_ids', []))
    submits = list(definition.get('submit_namespace_ids', []))
    if actor == 'default' and mode(config) == 'enforce':
        # Per-turn scope: every enabled project of the conversation domain the
        # owner can read; the stored binding only remains the on/off switch.
        reads = [n['id'] for n in store.namespaces() if n['enabled'] and allowed(n['id'], 'read')]
    kept_reads = [n for n in reads if allowed(n, 'read')]
    kept_submits = [n for n in submits if allowed(n, 'write') and n in kept_reads]
    dropped = sorted(set(reads) - set(kept_reads)) + sorted(set(submits) - set(kept_submits))
    result = {**definition, 'view': view}
    if mode(config) == 'enforce':
        result['read_namespace_ids'] = kept_reads
        result['submit_namespace_ids'] = kept_submits
        primary = result.get('primary_namespace_id')
        if primary not in kept_reads:
            result['primary_namespace_id'] = kept_reads[0] if kept_reads else None
    elif dropped:
        with store.connection(True) as c:
            store.audit(c, 'namespace.shadow_deny', actor,
                        {'projects': dropped, 'domains': sorted({str(domains.get(n)) for n in dropped})},
                        actor)
    return result


# -- people ---------------------------------------------------------------- #
class Person:
    """A governance account's per-domain rights over knowledge projects."""

    def __init__(self, config, user_id):
        control = ns.control_store(config)
        self.platform_admin = ns._platform_admin(control, user_id)
        self.domains = ns.user_domain_permissions(control, user_id)

    def allows(self, domain, permission):
        if self.platform_admin:
            return True
        permissions = self.domains.get(domain)
        if permissions is None:
            return False
        return permission == 'read' or permission in permissions

    def rights(self, domain):
        return {'can_read': self.allows(domain, 'read'),
                'can_write': self.allows(domain, 'knowledge.write'),
                'can_review': self.allows(domain, 'knowledge.admin')}


def check_person(config, store, person, permission, domain):
    """``permission`` is ``read``, ``knowledge.write`` or ``knowledge.admin``."""
    if person is None or person.allows(domain, permission):
        return True
    if mode(config) == 'enforce':
        if domain not in person.domains:
            raise KnowledgeError('项目不存在或不可见', 404)
        raise KnowledgeError(f'缺少该域的知识库权限：{permission}', 403)
    with store.connection(True) as c:
        store.audit(c, 'namespace.shadow_deny', str(domain), {'permission': permission, 'domain_id': domain},
                    'human')
    return False
