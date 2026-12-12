"""A small, read-only XML-RPC client for an Odoo instance.

Only the calls the upgrade needs are exposed, and every one of them reads. There
is deliberately no ``write``/``create``/``unlink``: the platform points this at
*production* to take a baseline, and a client that cannot write cannot damage it.
"""

from __future__ import annotations

import xmlrpc.client
from dataclasses import dataclass
from typing import Any, Protocol

#: ``execute_kw`` methods this client is allowed to call.
READ_METHODS = frozenset({"search_count", "search_read", "read_group", "fields_get"})


class OdooRpcError(RuntimeError):
    """Raised when the instance cannot be reached or refuses a call."""


class OdooReader(Protocol):
    """What the inventory and snapshot code needs from an Odoo connection.

    A protocol so tests (and the MCP, if it is ever wired in) can stand in for a
    live server.
    """

    def server_version(self) -> str: ...

    def search_read(
        self,
        model: str,
        domain: list,
        fields: list[str],
        *,
        limit: int = 0,
        order: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def search_count(self, model: str, domain: list) -> int: ...

    def read_group(
        self, model: str, domain: list, fields: list[str], groupby: list[str]
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class OdooConnection:
    """Where an instance is and how to sign in.

    ``secret`` should be an API key (Preferences -> Account Security), not a
    password: it can be revoked on its own and does not trigger 2FA.
    """

    url: str
    database: str
    login: str
    secret: str

    def __repr__(self) -> str:  # never print the key
        return (
            f"OdooConnection(url={self.url!r}, database={self.database!r}, "
            f"login={self.login!r}, secret='***')"
        )


class XmlRpcOdooReader:
    """:class:`OdooReader` over Odoo's external XML-RPC API."""

    def __init__(self, conn: OdooConnection, *, timeout: float = 120.0) -> None:
        self._conn = conn
        base = conn.url.rstrip("/")
        transport = _TimeoutTransport(timeout) if base.startswith("http://") else (
            _TimeoutSafeTransport(timeout)
        )
        self._common = xmlrpc.client.ServerProxy(
            f"{base}/xmlrpc/2/common", allow_none=True, transport=transport
        )
        self._models = xmlrpc.client.ServerProxy(
            f"{base}/xmlrpc/2/object", allow_none=True, transport=transport
        )
        self._uid: int | None = None

    # -- plumbing ---------------------------------------------------------------

    def _login(self) -> int:
        if self._uid is None:
            try:
                uid = self._common.authenticate(
                    self._conn.database, self._conn.login, self._conn.secret, {}
                )
            except (OSError, xmlrpc.client.Error) as exc:
                raise OdooRpcError(f"cannot reach {self._conn.url}: {exc}") from exc
            if not uid:
                raise OdooRpcError(
                    f"sign-in refused for {self._conn.login!r} on database "
                    f"{self._conn.database!r}"
                )
            self._uid = int(uid)
        return self._uid

    def _call(self, model: str, method: str, args: list, kwargs: dict) -> Any:
        if method not in READ_METHODS:  # defence in depth; nothing calls this
            raise OdooRpcError(f"refusing non-read method {method!r}")
        uid = self._login()
        try:
            return self._models.execute_kw(
                self._conn.database, uid, self._conn.secret, model, method, args, kwargs
            )
        except xmlrpc.client.Fault as exc:
            raise OdooRpcError(f"{model}.{method} failed: {exc.faultString}") from exc
        except (OSError, xmlrpc.client.Error) as exc:
            raise OdooRpcError(f"{model}.{method} failed: {exc}") from exc

    # -- OdooReader -------------------------------------------------------------

    def server_version(self) -> str:
        try:
            info = self._common.version()
        except (OSError, xmlrpc.client.Error) as exc:
            raise OdooRpcError(f"cannot reach {self._conn.url}: {exc}") from exc
        return str(info.get("server_version", ""))

    def search_read(self, model, domain, fields, *, limit=0, order=None):
        kwargs: dict[str, Any] = {"fields": fields, "context": {"active_test": False}}
        if limit:
            kwargs["limit"] = limit
        if order:
            kwargs["order"] = order
        return self._call(model, "search_read", [domain], kwargs)

    def search_count(self, model, domain):
        return int(self._call(model, "search_count", [domain], {}))

    def read_group(self, model, domain, fields, groupby):
        return self._call(
            model, "read_group", [domain, fields, groupby], {"lazy": False}
        )


class _TimeoutTransport(xmlrpc.client.Transport):
    def __init__(self, timeout: float) -> None:
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host):  # type: ignore[no-untyped-def]
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn


class _TimeoutSafeTransport(xmlrpc.client.SafeTransport):
    def __init__(self, timeout: float) -> None:
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host):  # type: ignore[no-untyped-def]
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn
