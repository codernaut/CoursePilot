from fastapi import APIRouter, Depends

from app.api.deps import CurrentUser, DbDep, SettingsDep, require_role
from app.models.enums import Role
from app.schemas.structure import (
    BlockOut,
    ModuleDetail,
    ModuleOut,
    ModulePatch,
    StructureOut,
    TitlePatch,
    YearOut,
)
from app.services import structure
from app.services.auth import SessionContext

router = APIRouter(tags=["structure"])

AdminDep = Depends(require_role(Role.ADMIN))
EditorDep = Depends(require_role(Role.ADMIN, Role.FACULTY))


@router.get("/structure", response_model=StructureOut)
async def get_structure(db: DbDep, settings: SettingsDep, _: CurrentUser) -> StructureOut:
    years = await structure.get_tree(db, settings.visible_years)
    return StructureOut(years=[YearOut.model_validate(y) for y in years])


@router.patch("/years/{year_id}", response_model=YearOut)
async def patch_year(
    year_id: str,
    body: TitlePatch,
    db: DbDep,
    settings: SettingsDep,
    ctx: SessionContext = AdminDep,
) -> YearOut:
    year = await structure.rename_year(db, ctx.user, year_id, body.title, settings.visible_years)
    return YearOut.model_validate(year)


@router.patch("/blocks/{block_id}", response_model=BlockOut)
async def patch_block(
    block_id: str,
    body: TitlePatch,
    db: DbDep,
    settings: SettingsDep,
    ctx: SessionContext = AdminDep,
) -> BlockOut:
    block = await structure.rename_block(db, ctx.user, block_id, body.title, settings.visible_years)
    return BlockOut.model_validate(block)


@router.get("/modules/{module_id}", response_model=ModuleDetail)
async def get_module(
    module_id: str, db: DbDep, settings: SettingsDep, _: CurrentUser
) -> ModuleDetail:
    module = await structure.get_module(db, module_id, settings.visible_years)
    return ModuleDetail.model_validate(module)


@router.patch("/modules/{module_id}", response_model=ModuleOut)
async def patch_module(
    module_id: str,
    body: ModulePatch,
    db: DbDep,
    settings: SettingsDep,
    ctx: SessionContext = EditorDep,
) -> ModuleOut:
    module = await structure.update_module(
        db,
        ctx.user,
        module_id,
        title=body.title,
        description=body.description,
        web_search_enabled=body.web_search_enabled,
        visible_years=settings.visible_years,
    )
    return ModuleOut.model_validate(module)
