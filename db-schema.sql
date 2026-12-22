-- Product schema reference for DAT01; this file is not an Alembic migration.
-- Revisions 20261021_01 and 20261021_02 initialize this BIGINT-based schema.
-- Existing account constraints from 20261013_01 are retained, including the status CHECK.
-- Apply migrations through `make migrate`, not by loading this draft into the app DB.
-- Sprint 1 assessment and AscendAPI import proposal: docs/data-model-review.md.

-- Local entity IDs use BIGSERIAL primary keys (PostgreSQL BIGINT plus a sequence).
-- References use BIGINT without their own sequence, including profiles.user_id.
-- Profiles reuse the user primary key to keep the one-profile-per-user relationship.
-- Credentials/session validation belong to the configured authentication adapter.
-- updated_at is maintained by SQLAlchemy on updates; there is no database trigger.
CREATE TABLE users (
    id BIGSERIAL PRIMARY KEY,
    -- Values: active, blocked, deleted.
    status VARCHAR(16) NOT NULL DEFAULT 'active',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE auth_accounts (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    issuer VARCHAR(512) NOT NULL,
    subject VARCHAR(255) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (issuer, subject)
);

CREATE INDEX ix_auth_accounts_user_id ON auth_accounts (user_id);

CREATE TABLE profiles (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    display_name VARCHAR(100),
    timezone VARCHAR(100),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    age INTEGER,
    height_cm NUMERIC(5,2),
    weight_kg NUMERIC(10,6),
    -- Explicit preference; no default. Values: metric, imperial.
    measurement_system VARCHAR(8),
    -- Private delivery endpoint or legacy HTTPS URL; blob reference never exposed.
    picture_url TEXT,
    picture_blob_name TEXT,
    -- Values: male, female. Required for nutritional requirement estimates.
    sex VARCHAR(6),
    -- Values: sedentary, light, moderate, high, very_high.
    activity_level VARCHAR(16),
    -- Values: en, es.
    language VARCHAR(2) NOT NULL DEFAULT 'en'
);

-- Selected direction, independent of physical targets and optional nutrition targets.
CREATE TABLE account_objective (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    -- Values: build_muscle, lose_fat, gain_weight, maintain_weight.
    objective VARCHAR(30) NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Feature persistence tables below are migrated; APIs/business rules remain feature work.
-- Business rules (bounds, valid states and ownership) belong in services.
-- Inline PRIMARY KEY, REFERENCES, NOT NULL and UNIQUE declarations define integrity.
-- No named CONSTRAINT clauses or business-rule CHECKs; validate business rules in services.
-- Enum-like categories use VARCHAR (or VARCHAR[] for multiple values), not PostgreSQL ENUMs.
-- Comments document values; proposed vocabularies remain pending product decisions.
-- Nullable catalogue owners need explicit visibility rules before feature delivery.

-- Nutrition section
-- Manages foods, recipes, and daily meal tracking.
-- Foods store nutritional values per 100g and can be used in multiple recipes.
-- Recipes contain ingredients with specific quantities and serving counts.
-- Each nutrition_day contains meals (breakfast, lunch, dinner, etc.).
-- Each meal contains individual foods or recipes with their consumed quantities.
-- Nutritional totals for meals and days are calculated using JOINs and SUMs,
-- based on food values, ingredient quantities, and recipe servings.

-- Food table
CREATE TABLE food (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT REFERENCES users(id),
    name VARCHAR(150) NOT NULL,
    brand VARCHAR(100),
    calories DECIMAL(8,2) NOT NULL,
    protein DECIMAL(8,2) NOT NULL,
    carbohydrates DECIMAL(8,2) NOT NULL,
    fats DECIMAL(8,2) NOT NULL,
    barcode VARCHAR(50),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    catalog_key VARCHAR(100) UNIQUE
);

-- Recipes with their declared serving count.
CREATE TABLE recipe (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT REFERENCES users(id),
    name VARCHAR(150) NOT NULL,
    description TEXT,
    instructions TEXT,
    servings INTEGER NOT NULL DEFAULT 1,
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

-- Recipe ingredients and their quantities in grams.
CREATE TABLE recipe_ingredient (
    id BIGSERIAL PRIMARY KEY,
    recipe_id BIGINT NOT NULL REFERENCES recipe(id),
    food_id BIGINT NOT NULL REFERENCES food(id),
    quantity_grams DECIMAL(8,2) NOT NULL
);

-- A user's local calendar date for nutrition logging.
CREATE TABLE nutrition_day (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id),
    date DATE NOT NULL,
    UNIQUE (user_id, date)
);

-- Meals belonging to a nutrition day.
CREATE TABLE meal (
    id BIGSERIAL PRIMARY KEY,
    nutrition_day_id BIGINT NOT NULL REFERENCES nutrition_day(id),
    -- Proposed values: breakfast, lunch, dinner, snack; final meal categories pending.
    meal_type VARCHAR(30) NOT NULL,
    UNIQUE (nutrition_day_id, meal_type)
);

-- Items in a meal, can be either a food or a recipe, but not both
CREATE TABLE meal_item (
    id BIGSERIAL PRIMARY KEY,
    meal_id BIGINT NOT NULL REFERENCES meal(id),
    food_id BIGINT REFERENCES food(id),
    recipe_id BIGINT REFERENCES recipe(id),
    quantity_grams DECIMAL(8,2),
    servings DECIMAL(8,2)
);

-- Chosen daily calorie and macronutrient targets.
CREATE TABLE nutrition_goal (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL UNIQUE REFERENCES users(id),
    calories DECIMAL(8,2) NOT NULL,
    protein DECIMAL(8,2) NOT NULL,
    carbohydrates DECIMAL(8,2) NOT NULL,
    fats DECIMAL(8,2) NOT NULL,
    -- Objective when this manual target was saved; null for legacy targets.
    objective VARCHAR(50)
);

-- Shared exercise structure for manual entry and optional Ascend imports.
-- Fields follow Ascend exercise details, using this schema's snake_case convention.
-- https://docs.ascendapi.com/api-reference/exercisedb-v2/exercises/getexercisebyid
-- https://docs.ascendapi.com/api-reference/exercisedb-v1/exercises/getexercisebyid
-- V2 exerciseType maps to one entry in exercise_types; V1 provides an array.
-- Only media resolution maps use JSONB; all other exercise fields are explicit.
-- external_id is optional: manually entered exercises need no provider identifier.
-- related_exercise_ids retains source identifiers, not local routine/session IDs.
-- Business validation and duplicate detection belong to services.
CREATE TABLE exercise (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT REFERENCES users(id),
    -- Values: gym, running, cycling, walking. Sprint 1 uses gym.
    activity_type VARCHAR(30) NOT NULL,
    name TEXT NOT NULL,
    overview TEXT,
    body_parts TEXT[],
    equipments TEXT[],
    -- Provider/manual classification, distinct from activity_type.
    -- Proposed values: strength, cardio, stretching, mobility; catalogue vocabulary pending.
    exercise_types VARCHAR(50)[],
    target_muscles TEXT[],
    secondary_muscles TEXT[],
    instructions TEXT[],
    exercise_tips TEXT[],
    variations TEXT[],
    keywords TEXT[],
    -- Proposed values: beginner, intermediate, advanced; catalogue vocabulary pending.
    difficulty VARCHAR(20),
    related_exercise_ids TEXT[],
    video_url TEXT,
    image_url TEXT,

    gif_urls JSONB,
    -- Values: manual, ascend_edb_v1, ascend_edb_v2; extend when another source is added.
    source VARCHAR(30) NOT NULL DEFAULT 'manual',
    external_id TEXT,
    imported_at TIMESTAMP WITH TIME ZONE,
    image_urls JSONB,
    picture_blob_name TEXT,
    deleted_at TIMESTAMP WITH TIME ZONE,
    -- True when the application's AI form check can analyse this catalogue exercise.
    -- Custom exercises are always false.
    form_check BOOLEAN NOT NULL DEFAULT false
);

-- Training routines, created by users or generated by AI
CREATE TABLE routine (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT REFERENCES users(id),
    name VARCHAR(150) NOT NULL,
    description TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    picture_blob_name TEXT, -- Private routine cover reference; never serialized to clients
    deleted_at TIMESTAMPTZ -- Hidden from active APIs; completed history keeps its origin
);

-- Routine exercises mirror session_exercise: exercise reference, order, notes and child sets.
CREATE TABLE routine_exercise (
    id BIGSERIAL PRIMARY KEY,
    routine_id BIGINT NOT NULL REFERENCES routine(id),
    exercise_id BIGINT NOT NULL REFERENCES exercise(id),
    exercise_order INTEGER NOT NULL,
    notes TEXT
);

-- Saved defaults for catalogue exercises without recorded account history.
-- Same numbered measurements as exercise_set; completion belongs only to performed sets.
-- The number of sets is the child-row count, not an aggregate sets column.
CREATE TABLE routine_exercise_set (
    id BIGSERIAL PRIMARY KEY,
    routine_exercise_id BIGINT NOT NULL REFERENCES routine_exercise(id),
    set_number INTEGER NOT NULL,
    reps INTEGER,
    weight_kg DECIMAL(12,6),
    duration_seconds INTEGER,
    distance_km DECIMAL(8,2)
);

-- Performed training, optionally started locally from a routine.
-- Start/tick persist a separate snapshot; Finish inserts confirmed results atomically.
CREATE TABLE training_session (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id),
    routine_id BIGINT REFERENCES routine(id),
    -- Values: gym, running, cycling, walking. Sprint 1 uses gym.
    activity_type VARCHAR(30) NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE NOT NULL,
    ended_at TIMESTAMP WITH TIME ZONE,
    notes TEXT,
    client_session_id UUID,
    payload_fingerprint VARCHAR(64),
    -- Formula version marks processed sessions, even when the score is NULL.
    league_score NUMERIC(40,0),
    league_volume_kg_reps NUMERIC(40,6),
    league_duration_us BIGINT,
    league_body_weight_kg NUMERIC(10,6),
    league_formula_version VARCHAR(100),
    title VARCHAR(150) DEFAULT 'Training session' NOT NULL,
    UNIQUE (user_id, client_session_id),
    UNIQUE (id, user_id)
);

-- Exercises actually recorded in a session, independent of template edits.
CREATE TABLE session_exercise (
    id BIGSERIAL PRIMARY KEY,
    session_id BIGINT NOT NULL REFERENCES training_session(id),
    exercise_id BIGINT NOT NULL REFERENCES exercise(id),
    exercise_order INTEGER NOT NULL,
    notes TEXT
);

-- Actual set results, separate from saved routine defaults.
-- Routine reads provide the owner's latest matching completed results as guidance,
-- falling back to saved defaults. Guidance is never an invented performed result.
-- Only explicitly recorded actual sets are inserted at Finish; never reuse history rows.
CREATE TABLE exercise_set (
    id BIGSERIAL PRIMARY KEY,
    session_exercise_id BIGINT NOT NULL REFERENCES session_exercise(id),
    set_number INTEGER NOT NULL,
    reps INTEGER,
    weight_kg DECIMAL(12,6),
    duration_seconds INTEGER,
    distance_km DECIMAL(8,2),
    completed BOOLEAN NOT NULL DEFAULT FALSE
);

-- Personal physical goals; metric/unit decisions remain pending.
CREATE TABLE physical_goal (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id),
    -- Values: build_muscle, lose_fat, gain_weight, maintain_weight.
    -- Target metric/unit and interpretation remain pending DEC-01.
    goal_type VARCHAR(50) NOT NULL,
    target_value DECIMAL(12,6) NOT NULL,
    start_date DATE NOT NULL DEFAULT CURRENT_DATE,
    target_date DATE,
    completed_at TIMESTAMP,
    -- Values: weight_kg (kg). NULL preserves legacy targets of unspecified metric.
    target_metric VARCHAR(16),
    UNIQUE (user_id, goal_type, target_metric)
);

-- User-owned dated observations for overall evolution and physical-goal progress.
-- Measurements remain available when goals change; units are explicit in column names.
CREATE TABLE body_measurement (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id),
    date DATE NOT NULL DEFAULT CURRENT_DATE,
    weight_kg DECIMAL(10,6),
    body_fat_percentage DECIMAL(5,2),
    muscle_mass_kg DECIMAL(10,6),
    waist_cm DECIMAL(5,2),
    chest_cm DECIMAL(5,2),
    arm_cm DECIMAL(5,2),
    thigh_cm DECIMAL(5,2),
    height_cm DECIMAL(5,2),
    request_id UUID,
    UNIQUE (user_id, request_id)
);
CREATE INDEX ix_body_measurement_user_id_date_id ON body_measurement (user_id, date, id);

-- Imported global catalogue identities; manual and user-owned exercises are independent.
CREATE UNIQUE INDEX ix_exercise_catalogue_source_external_id ON exercise (source, external_id)
WHERE user_id IS NULL AND external_id IS NOT NULL AND source <> 'manual';

-- Per-user saved exercises for quick filtering in exercise selection.
CREATE TABLE exercise_bookmark (
    user_id BIGINT NOT NULL REFERENCES users(id),
    exercise_id BIGINT NOT NULL REFERENCES exercise(id),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (user_id, exercise_id)
);

-- Per-user saved custom exercises from other users' shared workouts.
CREATE TABLE saved_custom_exercise (
    user_id BIGINT NOT NULL REFERENCES users(id),
    exercise_id BIGINT NOT NULL REFERENCES exercise(id),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (user_id, exercise_id)
);

-- Resumable snapshots are private and separate from immutable completed history.
CREATE TABLE session_draft (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id),
    client_session_id UUID NOT NULL,
    snapshot JSONB NOT NULL,
    completed_session_id BIGINT REFERENCES training_session(id),
    finish_update_routine BOOLEAN NOT NULL DEFAULT FALSE,
    UNIQUE (user_id, client_session_id)
);
CREATE UNIQUE INDEX ix_session_draft_active_user ON session_draft (user_id)
    WHERE completed_session_id IS NULL;

CREATE TABLE friendship (
    -- One row per pair, lower account ID first, so a pair cannot be duplicated
    user_low_id BIGINT NOT NULL REFERENCES users(id),
    user_high_id BIGINT NOT NULL REFERENCES users(id),
    -- Account that sent the request; one of the pair
    requester_id BIGINT NOT NULL REFERENCES users(id),
    -- Values: PENDING, ACCEPTED
    status VARCHAR(8) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    accepted_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (user_low_id, user_high_id)
);
CREATE INDEX ix_friendship_user_high_id ON friendship (user_high_id);

CREATE TABLE league (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    created_by BIGINT NOT NULL REFERENCES users(id),
    timezone VARCHAR(100),
    picture_blob_name TEXT,
    description TEXT,
    -- Values: weekly, biweekly, monthly. Applies to the next round.
    round_frequency VARCHAR(16) DEFAULT 'weekly' NOT NULL,
    -- Values: gym_volume, workout_count, training_minutes.
    scoring_formula VARCHAR(32) DEFAULT 'gym_volume' NOT NULL,
    -- Values: 0, 10, 20, 30; 0 means no minimum.
    minimum_workout_minutes SMALLINT DEFAULT 0 NOT NULL,
    -- Values: 1, 2, 3, NULL; NULL means unlimited.
    daily_workout_limit SMALLINT DEFAULT 1
);

-- Timezone-aware round boundaries preserve active round and result identities.
CREATE TABLE league_round (
    id BIGSERIAL PRIMARY KEY,
    league_id BIGINT NOT NULL REFERENCES league(id),
    start_at TIMESTAMP WITH TIME ZONE NOT NULL,
    end_at TIMESTAMP WITH TIME ZONE NOT NULL,
    -- Values: weekly, biweekly, monthly. Frozen for this round.
    round_frequency VARCHAR(16) DEFAULT 'weekly' NOT NULL,
    -- The scoring formula and limits active for the round.
    scoring_formula VARCHAR(32) DEFAULT 'gym_volume' NOT NULL,
    minimum_workout_minutes SMALLINT DEFAULT 0 NOT NULL,
    daily_workout_limit SMALLINT DEFAULT 1,
    UNIQUE (league_id, start_at),
    UNIQUE (league_id, id)
);

CREATE TABLE league_result (
    id BIGSERIAL PRIMARY KEY,
    league_id BIGINT NOT NULL,
    round_id BIGINT NOT NULL UNIQUE,
    snapshot JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    UNIQUE (league_id, id),
    FOREIGN KEY (league_id, round_id) REFERENCES league_round (league_id, id)
);


-- Friends doing the same workout together, joined through a shared link.
CREATE TABLE jam (
    id BIGSERIAL PRIMARY KEY,
    creator_id BIGINT NOT NULL REFERENCES users(id),
    -- Creator's routine every participant performs
    routine_id BIGINT NOT NULL REFERENCES routine(id),
    -- Routine name when created
    title VARCHAR(150) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    -- Links and joining stop at this instant (24 hours after creation)
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    -- Set when a participant ends the Jam for everyone before it expires
    ended_at TIMESTAMP WITH TIME ZONE,
    -- Participant who ended the Jam for everyone; null while open or if it expired
    ended_by BIGINT REFERENCES users(id)
);
CREATE INDEX ix_jam_creator_id ON jam (creator_id);

CREATE TABLE jam_participant (
    jam_id BIGINT NOT NULL REFERENCES jam(id),
    user_id BIGINT NOT NULL REFERENCES users(id),
    joined_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    -- The participant's own completed workout for this Jam
    training_session_id BIGINT UNIQUE REFERENCES training_session(id),
    PRIMARY KEY (jam_id, user_id)
);
CREATE INDEX ix_jam_participant_user_id ON jam_participant (user_id);

CREATE TABLE jam_link (
    -- SHA-256 of the link token
    token_hash VARCHAR(64) PRIMARY KEY,
    jam_id BIGINT NOT NULL REFERENCES jam(id),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX ix_jam_link_jam_id ON jam_link (jam_id);

CREATE TABLE jam_direct_invitation (
    id BIGSERIAL PRIMARY KEY,
    jam_id BIGINT NOT NULL REFERENCES jam(id) ON DELETE CASCADE,
    inviter_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    recipient_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- Values: pending, accepted, declined
    status VARCHAR(16) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    responded_at TIMESTAMP WITH TIME ZONE
);
CREATE INDEX ix_jam_direct_invitation_recipient_id ON jam_direct_invitation (recipient_id);
CREATE UNIQUE INDEX uq_jam_direct_invitation_open
    ON jam_direct_invitation (jam_id, recipient_id) WHERE responded_at IS NULL;

-- Posts, media, likes and comments. Posts may share completed workouts or saved league results.
CREATE TABLE post (
    id BIGSERIAL PRIMARY KEY,
    text TEXT NOT NULL,
    user_id BIGINT NOT NULL REFERENCES users(id),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    -- Values: PUBLIC, PRIVATE, LEAGUE, FRIENDS
    visibility VARCHAR(7) NOT NULL,
    -- Values: SESSION, LEAGUE_PENALTY, LEAGUE_RESULT, GENERAL
    type VARCHAR(14) NOT NULL,
    -- Shared completed workout; set for SESSION posts, at most one post per workout
    training_session_id BIGINT UNIQUE REFERENCES training_session(id),
    caption VARCHAR(160) DEFAULT '' NOT NULL,
    -- Target league for LEAGUE visibility or shared league results
    league_id BIGINT REFERENCES league(id),
    -- Shared saved round result; at most one post per user and result
    league_result_id BIGINT,
    -- Jam the shared workout was done in, shown on the post when the author chose to
    jam_id BIGINT REFERENCES jam(id),
    FOREIGN KEY (league_id, league_result_id) REFERENCES league_result (league_id, id),
    UNIQUE (user_id, league_result_id)
);
CREATE INDEX ix_post_league_id ON post (league_id);

CREATE TABLE file (
    id BIGSERIAL PRIMARY KEY,
    post_id BIGINT NOT NULL REFERENCES post(id),
    "order" INTEGER NOT NULL,
    -- Values: IMAGE, VIDEO
    type VARCHAR(5) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    url TEXT NOT NULL,
    file_name TEXT NOT NULL,
    -- Size in bytes
    file_size BIGINT NOT NULL
);
CREATE INDEX ix_file_post_id ON file (post_id);

CREATE TABLE post_like (
    post_id BIGINT NOT NULL REFERENCES post(id),
    user_id BIGINT NOT NULL REFERENCES users(id),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (post_id, user_id)
);

CREATE TABLE post_comment (
    id BIGSERIAL PRIMARY KEY,
    post_id BIGINT NOT NULL REFERENCES post(id),
    user_id BIGINT NOT NULL REFERENCES users(id),
    comment TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX ix_post_comment_post_id ON post_comment (post_id);

CREATE TABLE league_penalty_pool (
    league_id BIGINT NOT NULL REFERENCES league(id),
    effective_at TIMESTAMP WITH TIME ZONE NOT NULL,
    penalties TEXT[] NOT NULL,
    PRIMARY KEY (league_id, effective_at)
);

CREATE TABLE league_member (
    user_id BIGINT NOT NULL REFERENCES users(id),
    league_id BIGINT NOT NULL REFERENCES league(id),
    joined_date DATE DEFAULT CURRENT_DATE NOT NULL,
    joined_at TIMESTAMP WITH TIME ZONE,
    -- Values: admin, member. NULL denotes an unconverted legacy membership.
    role VARCHAR(16),
    last_seen_result_id BIGINT,
    PRIMARY KEY (user_id, league_id),
    FOREIGN KEY (league_id, last_seen_result_id) REFERENCES league_result (league_id, id)
);

-- Only hashes of temporary invitation tokens are stored.
-- Absence intervals preserve earlier memberships and awarded scores.
CREATE TABLE league_membership_absence (
    league_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    left_at TIMESTAMP WITH TIME ZONE NOT NULL,
    rejoined_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (league_id, user_id, left_at),
    FOREIGN KEY (user_id, league_id) REFERENCES league_member (user_id, league_id),
    CHECK (rejoined_at >= left_at)
);

CREATE UNIQUE INDEX uq_league_membership_absence_open
    ON league_membership_absence (league_id, user_id) WHERE rejoined_at IS NULL;

CREATE TABLE league_invitation (
    token_hash VARCHAR(64) PRIMARY KEY,
    league_id BIGINT NOT NULL REFERENCES league(id),
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL
);

CREATE TABLE league_direct_invitation (
    id BIGSERIAL PRIMARY KEY,
    league_id BIGINT NOT NULL REFERENCES league(id) ON DELETE CASCADE,
    inviter_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    recipient_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- Values: pending, accepted, declined
    status VARCHAR(16) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    responded_at TIMESTAMP WITH TIME ZONE
);
CREATE INDEX ix_league_direct_invitation_recipient_id ON league_direct_invitation (recipient_id);
CREATE UNIQUE INDEX uq_league_direct_invitation_open
    ON league_direct_invitation (league_id, recipient_id) WHERE responded_at IS NULL;

-- One credit per league and source session; the round controls the local-day cap.
CREATE TABLE league_score (
    league_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    round_id BIGINT NOT NULL,
    score NUMERIC(40,0) NOT NULL,
    local_day DATE NOT NULL,
    session_id BIGINT NOT NULL,
    volume_kg_reps NUMERIC(40,6),
    duration_us BIGINT NOT NULL,
    body_weight_kg NUMERIC(10,6),
    ended_at TIMESTAMP WITH TIME ZONE NOT NULL,
    formula_version VARCHAR(100) NOT NULL,
    PRIMARY KEY (league_id, session_id),
    FOREIGN KEY (user_id, league_id) REFERENCES league_member (user_id, league_id),
    FOREIGN KEY (league_id, round_id) REFERENCES league_round (league_id, id),
    FOREIGN KEY (session_id, user_id) REFERENCES training_session (id, user_id)
);
CREATE INDEX ix_league_score_member_day ON league_score (league_id, user_id, local_day, session_id);

-- Registered client installations for remote push notifications.
CREATE TABLE push_device (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    installation_id VARCHAR(64) NOT NULL,
    -- Values: android, ios
    platform VARCHAR(16) NOT NULL,
    -- Values: fcm, expo, apns
    provider VARCHAR(16) NOT NULL,
    push_token VARCHAR(4096) NOT NULL UNIQUE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    UNIQUE (user_id, installation_id)
);

CREATE INDEX ix_push_device_user_id ON push_device (user_id);

CREATE TABLE in_app_notification (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    actor_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
    kind VARCHAR(32) NOT NULL,
    target_id BIGINT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    read_at TIMESTAMP WITH TIME ZONE
);

CREATE INDEX ix_in_app_notification_user_id ON in_app_notification (user_id);

CREATE TABLE trainer_analysis (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    request_id UUID NOT NULL,
    question VARCHAR(30) NOT NULL,
    language VARCHAR(2) NOT NULL,
    metrics JSONB NOT NULL,
    answer JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    UNIQUE (user_id, request_id)
);

-- Account-scoped subscription plan, Free quota usage, and onboarding tour state.
CREATE TABLE user_subscriptions (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    -- Values: free, premium
    plan VARCHAR(16) NOT NULL DEFAULT 'free',
    premium_started_at TIMESTAMP WITH TIME ZONE,
    premium_period_ends_at TIMESTAMP WITH TIME ZONE,
    cancel_at_period_end BOOLEAN NOT NULL DEFAULT FALSE,
    free_period_started_at TIMESTAMP WITH TIME ZONE,
    free_form_checks_used INTEGER NOT NULL DEFAULT 0,
    free_agent_answers_used INTEGER NOT NULL DEFAULT 0,
    -- Values: pending, completed, dismissed
    tour_status VARCHAR(16) NOT NULL DEFAULT 'pending',
    tour_updated_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);

-- Idempotent form-check usage ledger per user and attempt.
CREATE TABLE form_check_usage_events (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    attempt_id VARCHAR(64) NOT NULL,
    counted BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    UNIQUE (user_id, attempt_id)
);

CREATE INDEX ix_form_check_usage_events_user_id ON form_check_usage_events (user_id);
