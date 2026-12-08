"""Permission mode and allowed workspace roots API router."""

from fastapi import APIRouter, Depends

from app.agent.permissions import policy as perms
from app.core.deps import project_id
from app.schemas.permissions import PermissionInfoResponse, PermissionRoots, PermissionUpdateResponse

router = APIRouter(prefix='/agent', tags=['permissions'])


@router.get('/permissions', response_model=PermissionInfoResponse, response_model_exclude_unset=True)
def permission_info(project: str = Depends(project_id)):
    return {
        'modes': [perms.describe(key) for key in perms.MODE_ORDER],
        'default': perms.DEFAULT_MODE,
        'roots': [str(item) for item in perms.allowed_roots(project)],
        'settings_roots': perms.settings_roots(),
        'project_dir': perms.project_dir(project),
        'blocked': perms.dangerous_summary(),
    }


@router.put('/permissions', response_model=PermissionUpdateResponse, response_model_exclude_unset=True)
def update_permission_roots(body: PermissionRoots, project: str = Depends(project_id)):
    saved = perms.save_settings_roots(body.roots)
    return {
        'ok': True,
        'roots': saved,
        'effective': [str(item) for item in perms.allowed_roots(project)],
    }
