"""Role-based access control. Enforced on the server for every request and every synced operation."""
from __future__ import annotations

from .schema import ROLE_ADMIN, ROLE_COLLECTOR

P_DASHBOARD = "dashboard.view"
P_CUSTOMERS_VIEW = "customers.view_basic"
P_CUSTOMERS_MANAGE = "customers.manage"
P_COLLECTIONS_CREATE = "collections.create"
P_COLLECTIONS_VIEW_OWN = "collections.view_own"
P_COLLECTIONS_VIEW_ALL = "collections.view_all"
P_COLLECTIONS_EDIT = "collections.edit"
P_COLLECTIONS_DELETE = "collections.delete"
P_BALANCES_VIEW = "balances.view"
P_BALANCES_MODIFY = "balances.modify"
P_RATES_MANAGE = "rates.manage"
P_EMPLOYEES_MANAGE = "employees.manage"
P_SETTINGS_MANAGE = "settings.manage"
P_REPORTS_VIEW = "reports.view_all"
P_KAPAT_MANAGE = "kapat.manage"  # private kapat rate and festival bonus balances: the owner only

_COLLECTOR = frozenset({P_DASHBOARD, P_CUSTOMERS_VIEW, P_COLLECTIONS_CREATE, P_COLLECTIONS_VIEW_OWN})
_ADMIN = _COLLECTOR | frozenset({
    P_CUSTOMERS_MANAGE, P_COLLECTIONS_VIEW_ALL, P_COLLECTIONS_EDIT, P_COLLECTIONS_DELETE, P_BALANCES_VIEW,
    P_BALANCES_MODIFY, P_RATES_MANAGE, P_EMPLOYEES_MANAGE, P_SETTINGS_MANAGE, P_REPORTS_VIEW, P_KAPAT_MANAGE,
})

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {ROLE_ADMIN: _ADMIN, ROLE_COLLECTOR: _COLLECTOR}


def permissions_for(role: str) -> frozenset[str]:
    return ROLE_PERMISSIONS.get(role, frozenset())


def can(role: str, permission: str) -> bool:
    return permission in permissions_for(role)
