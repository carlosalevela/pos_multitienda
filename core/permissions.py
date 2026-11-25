from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.exceptions import PermissionDenied


# `message` es el texto del 403 cuando el rol no alcanza (en español; DRF
# lo pone en inglés). Sin sesión sigue respondiendo 401, que es lo que la
# app usa para renovar el token.


class EsSuperAdmin(IsAuthenticated):
    message = "Solo el superadministrador puede hacer esto."

    def has_permission(self, request, view):
        return super().has_permission(request, view) and \
               request.user.rol == "superadmin"


class EsAdmin(IsAuthenticated):
    """Superadmin + admin de empresa."""
    message = "Solo el administrador puede hacer esto."

    def has_permission(self, request, view):
        return super().has_permission(request, view) and \
               request.user.rol in ["superadmin", "admin"]


class EsAdminOSupervisor(IsAuthenticated):
    """Superadmin + admin + supervisor."""
    message = "Solo el administrador o el supervisor pueden hacer esto."

    def has_permission(self, request, view):
        return super().has_permission(request, view) and \
               request.user.rol in ["superadmin", "admin", "supervisor"]


class EsAdminSupervisorOCajero(IsAuthenticated):
    """Superadmin + admin + supervisor + cajero."""
    message = "No tienes permiso para hacer esto."

    def has_permission(self, request, view):
        return super().has_permission(request, view) and \
               request.user.rol in ["superadmin", "admin", "supervisor", "cajero"]


# Alias semántico — mismo conjunto de roles
EsCualquierRol = EsAdminSupervisorOCajero


def ajenos_a_empresa(empresa_id, **grupos):
    """Nombres de lo que no es de la empresa [empresa_id].

    Las validaciones "¿es de tu empresa?" no aplican al superadmin, que
    maneja todas; pero ni él puede mezclar empresas en una misma operación
    (una compra de la empresa A con un producto de la B dejaba el producto
    de B en el inventario de A, y de ahí se vendía).

    Uso: ajenos_a_empresa(1, tienda=[t], producto=[p1, p2])
         → ["la tienda X", "el producto Y"] (sin repetir).
    """
    articulo = {"tienda": "la tienda", "producto": "el producto",
                "proveedor": "el proveedor", "cliente": "el cliente"}
    vistos = []
    for tipo, objetos in grupos.items():
        for o in objetos:
            if o is None or o.empresa_id == empresa_id:
                continue
            txt = f"{articulo.get(tipo, tipo)} {o.nombre}"
            if txt not in vistos:
                vistos.append(txt)
    return vistos


def es_superadmin(request):
    return request.user.rol == "superadmin"


def get_empresa(request):
    """Retorna la empresa del usuario. Para superadmin retorna None.
    Fallback: si empresa_id es None pero el usuario tiene tienda, infiere la empresa desde ahí.
    """
    user = request.user
    if user.rol == "superadmin":
        return None
    if user.empresa_id is not None:
        return user.empresa
    if user.tienda_id is not None and user.tienda and user.tienda.empresa_id is not None:
        return user.tienda.empresa
    raise PermissionDenied("El usuario no tiene una empresa asignada.")


def scope_qs(request, *querysets, campo_empresa="tienda__empresa", tienda_id=None):
    """Aplica filtro de empresa (y opcionalmente tienda) a uno o más querysets.

    Retorna el queryset filtrado (único) o una tupla (varios).
    """
    if es_superadmin(request):
        empresa_id = request.query_params.get("empresa")
        if empresa_id:
            querysets = tuple(
                qs.filter(**{f"{campo_empresa}_id": empresa_id})
                for qs in querysets
            )
    else:
        empresa   = get_empresa(request)
        querysets = tuple(
            qs.filter(**{campo_empresa: empresa})
            for qs in querysets
        )
    if tienda_id:
        querysets = tuple(qs.filter(tienda_id=tienda_id) for qs in querysets)
    return querysets[0] if len(querysets) == 1 else querysets