"""Offline policy example. All identities, stamps and approvals are trusted HOST inputs.
This is not an authenticator, an AstrBot hook, a database or a production text filter.
"""
from dataclasses import dataclass, replace
from re import fullmatch, search


@dataclass(frozen=True)
class Actor:
    provider: str       # trusted adapter/instance
    account: str        # adapter account, not a nickname
    workspace: str
    subject_id: str     # authenticated person within that namespace


@dataclass(frozen=True)
class Session:
    actor: Actor
    session_key: str
    generation: int = 1  # host rotates on unbind, reuse or audience change
    private: bool = True


@dataclass(frozen=True)
class Link:
    actor: Actor
    principal_id: str
    generation: int     # rotate even if the same actor is linked again


@dataclass(frozen=True)
class Binding:
    session: Session
    project_id: str
    binding_id: str     # new, never reused
    issuer: str
    link_generation: int


@dataclass(frozen=True)
class Approval:
    """A single host-confirmed publication, not a pointer to live private progress."""
    source: Binding
    recipient: Session
    recipient_link_generation: int
    issuer: str
    published_revision: int
    approved_progress: str
    publication_id: str  # host-generated opaque reference; never a source ID
    expected_epoch: int
    expires_at: int      # exclusive; host time only
    auto_inject: bool = False


@dataclass(frozen=True)
class State:
    """Trusted current snapshot for one project and one directed grant slot."""
    owner: Actor
    principal_id: str
    project_id: str
    links: tuple[Link, ...]
    bindings: tuple[Binding, ...]
    enabled: bool = False
    epoch: int = 1
    grant: Approval | None = None


@dataclass(frozen=True)
class Pending:
    """Private dispatch metadata only. Never accept a Pending object from a client."""
    recipient: Session
    route: str
    project_id: str
    epoch: int
    publication_id: str


def _valid_id(value):
    return type(value) is str and bool(value) and value == value.strip()


def _positive(value):
    return type(value) is int and value > 0


def _linked(state, session, generation):
    a = session.actor
    if (session.private is not True or not _positive(session.generation)
            or not _positive(generation) or not _positive(state.epoch)
            or not all(map(_valid_id, (a.provider, a.account, a.workspace, a.subject_id,
                                       session.session_key, state.principal_id, state.project_id)))):
        return False
    links = [link for link in state.links if link.actor == a]
    return (len(links) == 1 and links[0].principal_id == state.principal_id
            and _positive(links[0].generation) and links[0].generation == generation)


def bound(state, session):
    """Owner membership is independent of being a progress recipient."""
    if session.actor != state.owner or session.actor.provider != "chatui":
        return None
    rows = [b for b in state.bindings if b.session == session]
    if len(rows) != 1:
        return None
    b = rows[0]
    if (b.project_id == state.project_id and b.issuer == state.principal_id
            and _valid_id(b.binding_id) and _linked(state, session, b.link_generation)):
        return b
    return None


def safe_sample(text):
    # Deliberately narrow synthetic format, NOT a semantic privacy classifier.
    if (type(text) is not str or not 1 <= len(text) <= 120 or not text.strip()
            or not fullmatch(r"(?:[\u4e00-\u9fff，。；、 ]|QQ|ChatUI)+", text)):
        return False
    return not search(r"来源|原文|编号|链接|网址|截止|期限|周|星期|今天|明天|后天|[年月日号]", text)


def _valid(state, grant, now):
    return (state.enabled is True and grant is not None
            and grant.issuer == state.principal_id
            and bound(state, grant.source.session) == grant.source
            and grant.recipient.actor.provider == "qq"
            and _linked(state, grant.recipient, grant.recipient_link_generation)
            and _positive(grant.published_revision) and _positive(grant.expected_epoch)
            and type(grant.publication_id) is str
            and fullmatch(rf"pub_{grant.expected_epoch}_[0-9a-f]{{32}}",
                          grant.publication_id) is not None
            and type(grant.auto_inject) is bool
            and _positive(grant.expires_at) and _positive(now) and now < grant.expires_at
            and safe_sample(grant.approved_progress))


def publish(state, source, approval, current_revision, now):
    """Owner confirms one exact preview against the current snapshot, via host UI."""
    if (approval.source.session != source or approval.expected_epoch != state.epoch
            or not _positive(current_revision) or approval.published_revision != current_revision
            or not _valid(state, approval, now)):
        return None
    return replace(state, grant=approval, epoch=state.epoch + 1)


def revoke(state, source):
    """A bound ChatUI owner may revoke, including after the feature is disabled."""
    if bound(state, source) is None:
        return None
    return replace(state, grant=None, epoch=state.epoch + 1)


def _allowed(state, receiver, route, now):
    if not isinstance(state, State) or not isinstance(receiver, Session):
        return None
    g = state.grant
    if (route not in ("search", "inject", "by_id", "tool")
            or not _valid(state, g, now) or state.epoch != g.expected_epoch + 1
            or receiver != g.recipient or not _linked(state, receiver, g.recipient_link_generation)
            or (route == "inject" and not g.auto_inject)):
        return None
    return g


def begin(state, receiver, route, now, selector=None):
    """Only the approved field is searchable; no raw index/alias resolver is involved."""
    g = _allowed(state, receiver, route, now)
    if g is None:
        return None
    if route == "search":
        if type(selector) is not str or not selector or selector not in g.approved_progress:
            return None
    elif route == "by_id":
        if type(selector) is not str or selector != g.publication_id:
            return None
    elif selector is not None:  # no field expansion, raw ID or alias via tool/injection
        return None
    return Pending(receiver, route, state.project_id, state.epoch, g.publication_id)


def emit(current, receiver, pending, now):
    """Call on fresh host state at the serialized handoff boundary; never replay old text."""
    if (not isinstance(current, State) or not isinstance(pending, Pending)
            or pending.recipient != receiver or pending.epoch != current.epoch
            or pending.project_id != current.project_id):
        return None
    g = _allowed(current, receiver, pending.route, now)
    if g is None or g.publication_id != pending.publication_id:
        return None
    return {"progress": g.approved_progress}
