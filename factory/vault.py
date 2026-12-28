"""Platform credentials entered once and kept in the operating system's credential store."""

from __future__ import annotations

SERVICE = "faustyna"


class Vault:
    """In-memory values, mirrored to the system store when one is available."""

    def __init__(self, names: tuple[str, ...]):
        self.names = names
        self.values: dict[str, str] = {}
        self._backend = self._find_backend()
        for name in names if self._backend else ():
            try:
                value = self._backend.get_password(SERVICE, name)
            except Exception:  # locked or broken store: work without it
                self._backend = None
                break
            if value:
                self.values[name] = value

    @staticmethod
    def _find_backend():
        try:
            import keyring
            backend = keyring.get_keyring()
            # Below 1 are the "no store" backend and plaintext files.
            return backend if backend.priority >= 1 else None
        except Exception:
            return None

    @property
    def persistent(self) -> bool:
        return self._backend is not None

    def set(self, name: str, value: str) -> None:
        """Store a value; an empty one removes it."""
        if name not in self.names:
            raise KeyError(name)
        known = self.values.pop(name, None)
        if value:
            self.values[name] = value
        if self._backend and (value or known):
            try:
                if value:
                    self._backend.set_password(SERVICE, name, value)
                else:
                    self._backend.delete_password(SERVICE, name)
            except Exception:
                self._backend = None
