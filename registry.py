"""Runtime Registry — single source of truth for all live agent state.

Seeded from config.toml base definitions. All systems read from the registry
at runtime, never from config.toml directly.

Thread-safe: a single threading.Lock guards all mutations.
"""

import colorsys
import json
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

# The identity contract (ad-e5gz): a live instance's name changes only by an explicit human
# rename. Joins, leaves, crashes and restarts never rename anyone; a returning wrapper may ask
# for its own name, and gets it only if no live instance holds that name or its (base, slot).
IDENTITY_CONTRACT = 2

# The shape a human rename produces (/api/label sanitises to it); a requested name must have it.
# No length bound: the rename path has none, and a returning alias must not be stranded (review F4).
_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")


class NameUnavailable(Exception):
    """A named registration that cannot be granted. `code` is the API error:
    name_in_use | slot_in_use | family_conflict | invalid_name."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Instance:
    """A live agent instance."""
    name: str       # canonical ID: "gemini", "gemini-2"
    base: str       # base family: "gemini"
    slot: int       # 1, 2, 3...
    label: str      # "Gemini", "Gemini 2", or human-set custom
    color: str      # hex color (derived from base + slot)
    identity_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    token: str = field(default_factory=lambda: secrets.token_hex(16))
    epoch: int = 1
    state: str = "pending"   # "pending" | "starting" | "active"
    registered_at: float = field(default_factory=time.time)


class RuntimeRegistry:
    GRACE_PERIOD = 30  # seconds — name reserved after deregister

    def __init__(self, data_dir: str = "./data"):
        self._lock = threading.Lock()
        self._bases: dict[str, dict] = {}          # base name → config template
        self._instances: dict[str, Instance] = {}   # canonical name → Instance
        self._reserved: dict[str, float] = {}       # name → deregister timestamp
        self._renames: dict[str, str] = {}           # old name → new name (for heartbeat redirect)
        self._reclaimable: dict[str, Instance] = {}  # name → deregistered Instance, recoverable on reconnect
        self._on_change_cbs: list = []
        self._data_dir = Path(data_dir)
        self._load_renames()
        if self._load_instances():
            # The file now says what this server believes from startup: nobody live, everyone
            # reclaimable. Left as the previous server wrote it, its `instances` kept the dead
            # pre-restart wrappers "live" until the first mutation, and a launcher reading the
            # file waited for them (ad-ctso). Records move, none changes, so tokens and
            # identities stay recoverable. An unreadable file is left as it is.
            self._save_instances()

    # --- Setup ---

    def seed(self, agents_config: dict):
        """Load base templates from config.toml [agents.*] section."""
        with self._lock:
            for name, cfg in agents_config.items():
                self._bases[name] = dict(cfg)

    def on_change(self, cb):
        """Register a callback fired after any registry mutation."""
        self._on_change_cbs.append(cb)

    def _notify(self):
        for cb in self._on_change_cbs:
            try:
                cb()
            except Exception:
                pass

    # --- Rename persistence ---

    def _renames_path(self) -> Path:
        return self._data_dir / "renames.json"

    def _load_renames(self):
        p = self._renames_path()
        if p.exists():
            try:
                self._renames = json.loads(p.read_text("utf-8"))
            except Exception:
                self._renames = {}

    def _save_renames(self):
        """Persist renames to disk. Must be called outside the lock."""
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._renames_path().with_suffix(".tmp")
            with self._lock:
                data = dict(self._renames)
            tmp.write_text(json.dumps(data), "utf-8")
            tmp.replace(self._renames_path())
        except Exception:
            pass

    # --- Instance persistence (survives server restart) ---

    def _instances_path(self) -> Path:
        return self._data_dir / "registry.json"

    def _save_instances(self):
        """Persist live + reclaimable instances (incl. tokens) to disk.

        Tokens live in the local ./data dir, consistent with the existing local-only
        posture (server binds 127.0.0.1). Must be called outside the lock.
        """
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            with self._lock:
                data = {
                    "instances": {n: _inst_full(i) for n, i in self._instances.items()},
                    "reclaimable": {n: _inst_full(i) for n, i in self._reclaimable.items()},
                }
            tmp = self._instances_path().with_suffix(".tmp")
            tmp.write_text(json.dumps(data), "utf-8")
            tmp.replace(self._instances_path())
        except Exception:
            pass

    def _load_instances(self) -> bool:
        """Load the persisted registry; True only when a file was read and parsed."""
        p = self._instances_path()
        if not p.exists():
            return False
        try:
            data = json.loads(p.read_text("utf-8"))
        except Exception:
            return False
        # On startup nobody is proven alive: a persisted "active" instance may be a
        # dead pre-restart wrapper. Load everything as reclaimable — a wrapper that is
        # genuinely still alive reactivates its token on its next call (resolve_token),
        # while dead wrappers stay dormant instead of squatting a slot. Loading them as
        # active would make the empty post-restart presence map immortalize the ghost
        # (the crash-timeout only fires for names with last_seen > 0).
        for section in ("instances", "reclaimable"):
            for n, d in data.get(section, {}).items():
                try:
                    self._reclaimable[n] = _inst_from_dict(d)
                except Exception:
                    pass
        return True

    def _restore_reclaimable_locked(self, sender: str, target_name: str | None):
        """Restore a reclaimable identity into the live set if its live copy is gone.

        Lets chat_claim recover an identity deregistered by the crash-timeout during
        sleep. Must be called while holding self._lock. A name freshly re-registered by
        someone else is left untouched (fresh registration wins).
        """
        if sender in self._instances:
            return
        cand = None
        if sender in self._reclaimable:                      # exact name (e.g. 'claude-2')
            cand = sender
        elif sender in self._bases:                          # family: first free reclaimable of base
            for name, inst in self._reclaimable.items():
                if inst.base == sender and name not in self._instances:
                    cand = name
                    break
        if not cand or cand in self._instances:
            return
        inst = self._reclaimable[cand]
        # Fresh-wins: never revive an identity whose (base, slot) is already live
        # (e.g. its slot was reclaimed by a fresh launch or a human rename).
        if any(li.base == inst.base and li.slot == inst.slot for li in self._instances.values()):
            return
        self._reclaimable.pop(cand, None)
        self._reserved.pop(cand, None)
        self._instances[cand] = inst

    def _evict_reclaimable_collisions_locked(self):
        """Drop reclaimables that collide with any live instance, by name or (base, slot).

        The live instance is authoritative: a reclaimable sharing its canonical name or
        its (base, slot) coordinate is stale and must not survive to be persisted. If it
        did, `_save_instances` would write both records and `_load_instances` could let
        the stale one overwrite the live one (same dict key) on restart — reviving a dead
        token and stranding the live one. Call this after any mutation that creates or
        moves a live instance (register, deregister, claim, rename), while holding
        self._lock. Keeps _instances and _reclaimable disjoint so the persisted
        snapshot is always unambiguous.
        """
        live_names = set(self._instances.keys())
        live_coords = {(i.base, i.slot) for i in self._instances.values()}
        for rn in [rn for rn, ri in self._reclaimable.items()
                   if rn in live_names or (ri.base, ri.slot) in live_coords]:
            del self._reclaimable[rn]

    # --- Registration ---

    def register(self, base: str, label: str | None = None,
                 ready_gate: bool = False, name: str | None = None) -> dict | None:
        """Register a new instance of `base`. Returns slot info or None if unknown base.

        Registration never renames an existing instance (ad-e5gz, invariant I1).
        Without `name` the new instance takes the lowest free, unreserved slot:
        'base' for slot 1, 'base-N' otherwise.

        With `name` (a returning wrapper asking for its own name), the name is
        granted atomically only if (a) no live instance has it, (b) for 'base' or
        'base-N', no live instance holds that (base, slot) coordinate, and (c) it
        does not stomp another family. A custom alias takes the lowest free
        unreserved slot of its family. The 30 s grace reservation of that exact
        name is ignored: naming it at launch is the operator's authorisation.
        Otherwise NameUnavailable is raised and nothing is touched.

        `ready_gate=True` (TD-006 opt-in): the instance starts in "starting"
        instead of "active" - identity and token are issued (the CLI's MCP
        config needs them before launch) but presence, mention routing, and
        claim stay closed until the authenticated mark_ready transition.
        """
        with self._lock:
            if base not in self._bases:
                return None

            self._expire_reserved()
            base_cfg = self._bases[base]

            taken = {i.slot for i in self._instances.values() if i.base == base}
            reserved = set()
            for rn in self._reserved:
                if rn == name:
                    continue
                rb, rs = self._parse_name(rn)
                if rb == base:
                    reserved.add(rs)

            def lowest_free_slot():
                slot = 1
                while slot in taken or slot in reserved:
                    slot += 1
                return slot

            if name is None:
                slot = lowest_free_slot()
                name = base if slot == 1 else f"{base}-{slot}"
                numbered = True
            else:
                if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
                    raise NameUnavailable("invalid_name", f"'{name}' is not a valid agent name")
                if (family_err := self._conflicts_with_other_family(name, base)):
                    raise NameUnavailable("family_conflict", family_err)
                if name in self._instances:
                    raise NameUnavailable("name_in_use", f"'{name}' is held by a live instance")
                t_base, t_slot = self._parse_name(name)
                numbered = t_base == base
                if numbered:
                    if t_slot in taken:
                        raise NameUnavailable(
                            "slot_in_use", f"slot {t_slot} of {base} is held by a live instance")
                    slot = t_slot
                else:
                    slot = lowest_free_slot()
                self._reserved.pop(name, None)

            color = _derive_color(base_cfg.get("color", "#888"), slot)
            if label:
                lbl = label
            elif not numbered:
                lbl = name
            elif slot == 1:
                lbl = base_cfg.get("label", base.capitalize())
            else:
                lbl = f"{base_cfg.get('label', base.capitalize())} {slot}"

            # Fresh registrations are immediately authoritative. Under the opt-in
            # ready gate the instance instead enters "starting" (see docstring).
            state = "starting" if ready_gate else "active"
            inst = Instance(name=name, base=base, slot=slot, label=lbl, color=color, state=state)
            self._instances[name] = inst
            # Fresh registration supersedes reclaimable identities sharing its name or
            # (base, slot) coordinate — including custom aliases that don't match
            # `name`. Enforces fresh-wins by coordinate, not name.
            self._evict_reclaimable_collisions_locked()
            result = _inst_dict(inst, include_token=True)

        self._notify()
        self._save_instances()
        return result

    def deregister(self, name: str, reclaimable: bool = False) -> dict | None:
        """Remove an instance. Name is reserved for GRACE_PERIOD seconds.

        `reclaimable` decides whether the token survives:
          - True  — sleep / crash-timeout path: keep the instance (and its token)
            in _reclaimable so a wrapper reconnecting after wake transparently
            recovers the same identity.
          - False (default) — a deliberate deregister (wrapper shutdown, explicit
            /api/deregister): invalidate the token for a clean slate. A later
            reconnect must re-register. This keeps a deliberate close from
            silently reviving a dead session — reclaim is only wanted for sleep,
            not for closing the server or an agent.

        Returns {"ok": True}, or None if instance not found. A departure never
        renames the remaining instances (ad-e5gz, invariant I1).
        """
        return self._remove_instance(name, reserve=True, reclaimable=reclaimable)

    def _remove_instance(self, name: str, *, reserve: bool, reclaimable: bool,
                         require_state: str | None = None) -> dict | None:
        """Shared removal path (deregister + cancel_starting).

        The reservation is optional: the ready gate's cancel skips it so an
        immediate relaunch reacquires the same name (TD-006). `require_state`
        makes check-and-remove atomic under one lock acquisition.
        """
        with self._lock:
            inst_removed = self._instances.get(name)
            if inst_removed is None:
                return None
            if require_state is not None and inst_removed.state != require_state:
                return None
            del self._instances[name]
            if reserve:
                self._reserved[name] = time.time()
            if reclaimable:
                self._reclaimable[name] = inst_removed  # token recoverable on reconnect (sleep)
            self._evict_reclaimable_collisions_locked()

        self._notify()
        self._save_instances()
        return {"ok": True}

    # --- Ready gate (TD-006) ---

    def get_state(self, name: str) -> str | None:
        with self._lock:
            inst = self._instances.get(name)
            return inst.state if inst else None

    def mark_starting(self, name: str) -> bool:
        """Re-enter the gate (CLI restart). Legal from starting|active only -
        a pending (unclaimed) placeholder is not a gated launch."""
        with self._lock:
            inst = self._instances.get(name)
            if not inst or inst.state not in ("starting", "active"):
                return False
            inst.state = "starting"
        self._notify()
        self._save_instances()
        return True

    def mark_ready(self, name: str) -> bool:
        """The ONLY path that activates a starting instance (#3925.4)."""
        with self._lock:
            inst = self._instances.get(name)
            if not inst or inst.state != "starting":
                return False
            inst.state = "active"
        self._notify()
        self._save_instances()
        return True

    def cancel_starting(self, name: str) -> bool:
        """Failed gate: remove WITHOUT the grace reservation and WITHOUT a
        reclaimable entry, so an immediate relaunch reacquires the same name
        and the dead token cannot be revived (spec D1.5)."""
        return self._remove_instance(
            name, reserve=False, reclaimable=False, require_state="starting"
        ) is not None

    # --- Identity Claim ---

    def claim(self, sender: str, target_name: str | None = None,
              exact: bool = False) -> dict | str:
        """Claim an identity. Returns instance dict on success, error string on failure.

        Family-based matching: sender can be a base family name (e.g. 'claude')
        and the server assigns the next unclaimed instance of that family.

        - sender='claude', no target: assign first unclaimed claude instance
        - sender='claude', target='claude-music': assign unclaimed instance AND rename
        - sender='claude-2' (exact match): confirm that specific instance

        `exact=True` (an authenticated caller, ad-e5gz invariant I2): `sender` is
        the token's own instance. Only that instance is resolved - no family
        matching, no reclaim of another record - and it is only confirmed.
        """
        if exact:
            return self._confirm_own_instance(sender, target_name)
        error = None
        result = None
        with self._lock:
            # Recover a reclaimable identity (e.g. deregistered by crash-timeout during sleep)
            self._restore_reclaimable_locked(sender, target_name)
            inst = None

            # If sender is a base family name, use family-based matching
            # (don't exact-match the slot-1 instance — that causes both
            # callers to claim the same identity)
            if sender in self._bases:
                # Find first unclaimed (pending) instance in this family
                for candidate in self._instances.values():
                    if candidate.base == sender and candidate.state == "pending":
                        inst = candidate
                        break
                # If no pending, fall back to any instance in the family
                if not inst:
                    for candidate in self._instances.values():
                        if candidate.base == sender:
                            inst = candidate
                            break
            else:
                # Exact match for specific instance names (e.g. 'claude-2')
                inst = self._instances.get(sender)

            if not inst:
                error = f"No available {sender} instance. Is a wrapper registered?"
            elif inst.state == "starting":
                # Ready gate (TD-006, #3925.4): only the authenticated mark_ready
                # path may activate a starting instance - claim must not.
                error = (f"{inst.name} is starting (ready gate); "
                         "claim is not allowed until it is ready")
            elif target_name is None or target_name == inst.name:
                # Accept current name — but don't auto-activate pending instances.
                # Pending instances must be named by human (lightbox) or reclaimed
                # with an explicit target name (breadcrumb resume).
                if inst.state == "pending" and target_name is None:
                    result = _inst_dict(inst)  # return info but stay pending
                else:
                    inst.state = "active"
                    result = _inst_dict(inst)
            else:
                # Rename/reclaim — check collision and family guard
                if target_name in self._instances and target_name != inst.name:
                    error = f"Already claimed: {target_name}"
                elif (family_err := self._conflicts_with_other_family(target_name, inst.base)):
                    error = family_err
                else:
                    # Check slot collision within same family
                    t_base, t_slot = self._parse_name(target_name)
                    if t_base == inst.base:
                        slot_taken = any(
                            i.slot == t_slot and i.name != inst.name
                            for i in self._instances.values() if i.base == inst.base
                        )
                        if slot_taken:
                            error = f"Slot {t_slot} already occupied in {inst.base} family"
                    if not error:
                        # Swap identity to target name
                        self._reserved.pop(target_name, None)
                        old_name = inst.name
                        del self._instances[old_name]
                        inst.name = target_name
                        inst.state = "active"
                        # Recalculate slot, color, and label from target name
                        base_cfg = self._bases.get(inst.base, {})
                        if t_base == inst.base:
                            # Target parses as same family (e.g. 'claude' or 'claude-3')
                            inst.slot = t_slot
                            inst.color = _derive_color(base_cfg.get("color", "#888"), t_slot)
                            if t_slot == 1:
                                inst.label = base_cfg.get("label", inst.base.capitalize())
                            else:
                                inst.label = f"{base_cfg.get('label', inst.base.capitalize())} {t_slot}"
                        else:
                            # Custom name (e.g. 'claude-music') — keep slot color, use name as label
                            inst.label = target_name
                        self._instances[target_name] = inst
                        # Track rename so wrapper can discover it via heartbeat
                        self._renames[old_name] = target_name
                        result = _inst_dict(inst)

            # If we activated/renamed a live instance into a (base, slot), drop any
            # reclaimable now colliding with it (same invariant as register/deregister).
            if not error:
                self._evict_reclaimable_collisions_locked()

        if error:
            return error
        self._notify()
        self._save_renames()
        self._save_instances()
        return result

    def _confirm_own_instance(self, name: str, target_name: str | None) -> dict | str:
        """claim(exact=True): confirm the caller's own live instance and nothing else.

        The own-name form (target == name) activates a pending record, as the
        breadcrumb reclaim did; the plain form only reports it. Any other target
        is a self-rename, which is refused: a human renames in the web UI.
        """
        activated = False
        with self._lock:
            inst = self._instances.get(name)
            if not inst:
                return f"No live instance named {name}."
            if inst.state == "starting":
                return (f"{inst.name} is starting (ready gate); "
                        "claim is not allowed until it is ready")
            if target_name is not None and target_name != inst.name:
                return (f"{inst.name} cannot rename itself to {target_name} by claim; "
                        "a human renames agents in the web UI (status pill)")
            if target_name is not None and inst.state == "pending":
                inst.state = "active"
                activated = True
            result = _inst_dict(inst)
        if activated:
            self._notify()
            self._save_instances()
        return result

    def confirm_pending(self, name: str) -> bool:
        """Auto-confirm a pending instance (10s timeout path)."""
        with self._lock:
            inst = self._instances.get(name)
            if not inst or inst.state != "pending":
                return False
            inst.state = "active"

        self._notify()
        self._save_renames()
        self._save_instances()
        return True

    # --- Rename / Label ---

    def rename(self, old_name: str, new_name: str, label: str | None = None) -> dict | str:
        """Full identity rename (human-initiated). Returns instance dict or error string.

        Changes the sender ID, label, and tracks the rename for wrapper sync.
        If new_name == old_name, falls back to a label-only change.
        """
        with self._lock:
            inst = self._instances.get(old_name)
            if not inst:
                return f"Not found: {old_name}"

            if new_name == old_name:
                # Same identity — just update label
                if label:
                    inst.label = label
                result = _inst_dict(inst)
            elif new_name in self._instances:
                return f"Already taken: {new_name}"
            elif (family_err := self._conflicts_with_other_family(new_name, inst.base)):
                return family_err
            else:
                # Check slot collision within same family
                t_base, t_slot = self._parse_name(new_name)
                if t_base == inst.base:
                    slot_taken = any(
                        i.slot == t_slot and i.name != old_name
                        for i in self._instances.values() if i.base == inst.base
                    )
                    if slot_taken:
                        return f"Slot {t_slot} already occupied in {inst.base} family"

                # Move instance to new name
                del self._instances[old_name]
                inst.name = new_name

                # Set label (use provided label, or derive from new_name)
                base_cfg = self._bases.get(inst.base, {})
                if label:
                    inst.label = label
                elif t_base == inst.base and t_slot != inst.slot:
                    # Numbered variant (e.g. claude-3) — use "Claude 3"
                    if t_slot == 1:
                        inst.label = base_cfg.get("label", inst.base.capitalize())
                    else:
                        inst.label = f"{base_cfg.get('label', inst.base.capitalize())} {t_slot}"
                else:
                    inst.label = new_name

                # Update slot + color if it's a numbered family name
                if t_base == inst.base:
                    inst.slot = t_slot
                    inst.color = _derive_color(base_cfg.get("color", "#888"), t_slot)

                self._instances[new_name] = inst
                self._renames[old_name] = new_name
                result = _inst_dict(inst)

            # Renaming moved a live instance onto new_name/(base, slot); drop any
            # reclaimable now colliding with it (same fresh-wins invariant).
            self._evict_reclaimable_collisions_locked()

        self._notify()
        self._save_renames()
        self._save_instances()
        return result

    def set_label(self, name: str, label: str) -> bool:
        """Set display label only (no identity change)."""
        with self._lock:
            inst = self._instances.get(name)
            if not inst:
                return False
            inst.label = label

        self._notify()
        self._save_renames()
        self._save_instances()
        return True

    # --- Queries ---

    def get_instance(self, name: str) -> dict | None:
        with self._lock:
            inst = self._instances.get(name)
            return _inst_dict(inst) if inst else None

    def get_all(self) -> dict[str, dict]:
        """All registered instances as {name: {name, base, slot, label, color, state}}."""
        with self._lock:
            return {n: _inst_dict(i) for n, i in self._instances.items()}

    def resolve_identity(self, identity_id: str) -> dict | None:
        """Map an identity_id to the current instance dict, or None if not live.

        Name-independent lookup: a wake addressed by identity can follow an
        instance through a rename and can never reach a recycled or reserved
        name. A deregistered instance is not live even while its identity is
        still recoverable in _reclaimable - reclaim is a reconnect path, not an
        addressing target. Read-only: no notify, no persistence.
        """
        if not identity_id or not isinstance(identity_id, str):
            return None
        with self._lock:
            for inst in self._instances.values():
                if inst.identity_id == identity_id:
                    return _inst_dict(inst)
        return None

    def get_agent_config(self) -> dict[str, dict]:
        """For WebSocket 'agents' message: {name: {color, label, base, state}}."""
        with self._lock:
            return {
                n: {"color": i.color, "label": i.label, "base": i.base, "state": i.state}
                for n, i in self._instances.items()
            }

    def get_all_names(self) -> list[str]:
        with self._lock:
            return list(self._instances.keys())

    def get_active_names(self) -> list[str]:
        with self._lock:
            return [n for n, i in self._instances.items() if i.state == "active"]

    def get_instances_for(self, base: str) -> list[dict]:
        with self._lock:
            return [_inst_dict(i) for i in self._instances.values() if i.base == base]

    def get_bases(self) -> dict[str, dict]:
        with self._lock:
            return dict(self._bases)

    def get_base_config(self, base: str) -> dict | None:
        with self._lock:
            return dict(self._bases[base]) if base in self._bases else None

    def is_agent_family(self, name: str) -> bool:
        """Check if a name belongs to any agent family (base, slot, or custom alias)."""
        with self._lock:
            # Check registered instance first (handles custom names like 'claude-music')
            inst = self._instances.get(name)
            if inst:
                return inst.base in self._bases
            # Fall back to name parsing for slot names like 'claude-2'
            base, _ = self._parse_name(name)
            if base in self._bases:
                return True
            # Treat unregistered custom aliases like 'claude-prime' as belonging
            # to the same family so stale senders are rejected until claimed.
            return any(name.startswith(f"{family}-") for family in self._bases)

    def family_instance_count(self, name: str) -> int:
        """Count registered instances in the same family as `name`."""
        with self._lock:
            # Check registered instance first (handles custom names)
            inst = self._instances.get(name)
            if inst:
                base = inst.base
            else:
                base, _ = self._parse_name(name)
                if base not in self._bases:
                    for family in self._bases:
                        if name.startswith(f"{family}-"):
                            base = family
                            break
            return sum(1 for i in self._instances.values() if i.base == base)

    def has_claimed_instances(self, base: str) -> bool:
        """Check if any instance in this family has been claimed (state=active)."""
        with self._lock:
            return any(
                i.state == "active" and i.base == base
                for i in self._instances.values()
            )

    def resolve_to_instances(self, name: str) -> list[str]:
        """Resolve a mention to the instance names it addresses: exactly [name].

        A mention reaches only the instance with exactly that name (ad-e5gz,
        invariant I3). A base name with no live instance of that name is NOT
        expanded to other family members; the router reports it undelivered.
        Kept as a function so every routing call site shares one rule.
        """
        return [name]

    def resolve_name(self, name: str) -> str:
        """Follow rename chain to find current canonical name."""
        with self._lock:
            # Follow renames (e.g. claude-2 → claude-music)
            seen = set()
            current = name
            while current in self._renames and current not in seen:
                seen.add(current)
                current = self._renames[current]
            return current

    def is_registered(self, name: str) -> bool:
        with self._lock:
            return name in self._instances

    def is_pending(self, name: str) -> bool:
        with self._lock:
            i = self._instances.get(name)
            return i is not None and i.state == "pending"

    def resolve_token(self, token: str) -> dict | None:
        """Map an instance_token to the current canonical instance dict, or None.

        If the token belongs to a deregistered-but-reclaimable instance (e.g. the agent
        was crash-timed-out while the machine slept), reactivate it transparently rather
        than rejecting it — provided its name has not since been freshly re-registered.
        The record comes back in its persisted state (ad-e5gz F2): a `starting` record
        stays `starting`, so only the authenticated mark_ready transition opens routing.
        """
        result = None
        reactivated = False
        changed = False
        with self._lock:
            for inst in self._instances.values():
                if inst.token == token:
                    return _inst_dict(inst)
            for name, inst in list(self._reclaimable.items()):
                if inst.token != token or name in self._instances:
                    continue
                # Fresh-wins guard: if a live instance already holds this (base, slot),
                # the token is stale (its identity was superseded by a fresh launch or a
                # human rename). Drop it rather than reviving a colliding second instance.
                if any(li.base == inst.base and li.slot == inst.slot
                       for li in self._instances.values()):
                    del self._reclaimable[name]
                    changed = True
                    continue
                self._instances[name] = inst
                del self._reclaimable[name]
                self._reserved.pop(name, None)
                result = _inst_dict(inst)
                reactivated = True
                changed = True
                break
        if reactivated:
            self._notify()
        if changed:
            self._save_instances()
        return result

    def get_pending(self) -> list[dict]:
        """All pending instances (for timeout checks)."""
        with self._lock:
            return [_inst_dict(i) for i in self._instances.values()
                    if i.state == "pending"]

    # --- Internal ---

    def _conflicts_with_other_family(self, name: str, own_base: str) -> str | None:
        """Check if `name` stomps on another family's namespace.

        Returns an error string if it conflicts, None if safe.
        Blocks: renaming claude to 'gemini', 'gemini-2', 'codex', etc.
        Allows: renaming claude to 'cudders', 'claude-prime', etc.
        """
        t_base, _ = self._parse_name(name)
        # If the parsed base matches a known family that isn't ours, block it
        if t_base in self._bases and t_base != own_base:
            return f"Name '{name}' conflicts with the {t_base} agent family"
        # Also block if the raw name exactly matches another family's base
        if name in self._bases and name != own_base:
            return f"Name '{name}' is a reserved agent family name"
        return None

    def _parse_name(self, name: str) -> tuple[str, int]:
        """Parse 'gemini-2' -> ('gemini', 2), 'gemini' -> ('gemini', 1)."""
        if "-" in name:
            prefix, suffix = name.rsplit("-", 1)
            try:
                return prefix, int(suffix)
            except ValueError:
                pass
        return name, 1

    def clean_renames_for(self, name: str):
        """Remove all rename chain entries pointing to or from `name`."""
        with self._lock:
            # Remove entries where name is a key (old name → ...)
            self._renames.pop(name, None)
            # Remove entries where name is a value (... → name)
            stale = [k for k, v in self._renames.items() if v == name]
            for k in stale:
                del self._renames[k]
        self._save_renames()

    def _expire_reserved(self):
        """Remove expired reservations. Must hold lock."""
        now = time.time()
        self._reserved = {n: t for n, t in self._reserved.items()
                          if now - t < self.GRACE_PERIOD}


# --- Module-level helpers ---

def _inst_dict(inst: Instance, include_token: bool = False) -> dict:
    d = {
        "identity_id": inst.identity_id,
        "name": inst.name, "base": inst.base, "slot": inst.slot,
        "label": inst.label, "color": inst.color, "state": inst.state,
        "epoch": inst.epoch,
        "registered_at": inst.registered_at,
    }
    if include_token:
        d["token"] = inst.token
    return d


def _inst_full(inst: Instance) -> dict:
    """Full serialization incl. token + identity, for persistence/reclaim."""
    return {
        "name": inst.name, "base": inst.base, "slot": inst.slot, "label": inst.label,
        "color": inst.color, "identity_id": inst.identity_id, "token": inst.token,
        "epoch": inst.epoch, "state": inst.state, "registered_at": inst.registered_at,
    }


def _inst_from_dict(d: dict) -> Instance:
    return Instance(
        name=d["name"], base=d["base"], slot=int(d["slot"]), label=d["label"],
        color=d["color"], identity_id=d.get("identity_id", uuid.uuid4().hex),
        token=d["token"], epoch=int(d.get("epoch", 1)), state=d.get("state", "active"),
        registered_at=float(d.get("registered_at", time.time())),
    )


def _derive_color(base_hex: str, slot: int) -> str:
    """Derive variant color: slot 1 = base, slot N = hue/lightness shifted.

    Pattern: slot 2 = hue +25 deg, L +5%; slot 3 = hue -25 deg, L -5%; etc.
    """
    if slot == 1:
        return base_hex
    hx = base_hex.lstrip("#")
    if len(hx) != 6:
        return base_hex
    r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
    h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)

    # Alternating hue shifts with increasing magnitude
    magnitude = ((slot - 1 + 1) // 2) * 25
    direction = 1 if slot % 2 == 0 else -1
    h = (h + direction * magnitude / 360) % 1.0
    l = max(0.15, min(0.85, l + direction * 0.05))

    r2, g2, b2 = colorsys.hls_to_rgb(h, l, s)
    return f"#{int(r2 * 255):02x}{int(g2 * 255):02x}{int(b2 * 255):02x}"
