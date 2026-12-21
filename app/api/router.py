from fastapi import APIRouter

from app.features.accounts.router import auth_router
from app.features.accounts.router import router as accounts_router
from app.features.goals.progress_router import router as progress_router
from app.features.goals.router import router as objective_router
from app.features.jams.direct_invitations_router import (
    jam_direct_router,
    me_jam_invitations_router,
)
from app.features.jams.router import invitation_router as jam_invitation_router
from app.features.jams.router import router as jams_router
from app.features.leagues.direct_invitations_router import (
    league_direct_router,
    me_league_invitations_router,
)
from app.features.leagues.penalties_router import router as league_penalties_router
from app.features.leagues.results_router import router as league_results_router
from app.features.leagues.router import invitation_router
from app.features.leagues.router import router as leagues_router
from app.features.leagues.standings_router import router as league_standings_router
from app.features.notifications.inbox import router as inbox_router
from app.features.notifications.router import router as notifications_router
from app.features.nutrition.router import (
    meal_router,
    nutrition_goal_router,
    recipe_router,
)
from app.features.nutrition.router import (
    router as nutrition_router,
)
from app.features.posts.router import router as posts_router
from app.features.social.router import friends_router, people_router
from app.features.subscriptions.router import router as subscriptions_router
from app.features.trainer.router import router as trainer_router
from app.features.training.router import router as training_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(inbox_router)
api_router.include_router(trainer_router)

api_router.include_router(leagues_router)
api_router.include_router(league_direct_router)
api_router.include_router(me_league_invitations_router)
api_router.include_router(league_penalties_router)
api_router.include_router(league_results_router)
api_router.include_router(league_standings_router)
api_router.include_router(invitation_router)
api_router.include_router(accounts_router)
api_router.include_router(subscriptions_router)
api_router.include_router(notifications_router)
api_router.include_router(auth_router)
api_router.include_router(objective_router)
api_router.include_router(progress_router)
api_router.include_router(nutrition_router)
api_router.include_router(recipe_router)
api_router.include_router(training_router)
api_router.include_router(nutrition_goal_router)
api_router.include_router(meal_router)
api_router.include_router(posts_router)
api_router.include_router(friends_router)
api_router.include_router(jams_router)
api_router.include_router(jam_direct_router)
api_router.include_router(me_jam_invitations_router)
api_router.include_router(jam_invitation_router)
api_router.include_router(people_router)
