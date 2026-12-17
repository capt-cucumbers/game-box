from fastapi import APIRouter

from game_box.app.routes.v1.games import games_router
from game_box.app.routes.v1.jobs import jobs_v1_router
from game_box.app.routes.v1.library import library_router
from game_box.app.routes.v1.meta import meta_router
from game_box.app.routes.v1.sources import sources_router
from game_box.app.routes.v1.system import system_router

api_v1_router: APIRouter = APIRouter(prefix="/api/v1", tags=["v1"])
api_v1_router.include_router(system_router)
api_v1_router.include_router(sources_router)
api_v1_router.include_router(games_router)
api_v1_router.include_router(meta_router)
api_v1_router.include_router(library_router)
api_v1_router.include_router(jobs_v1_router)

__all__ = ["api_v1_router"]
