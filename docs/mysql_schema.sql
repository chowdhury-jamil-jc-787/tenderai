-- Fresh schema reference only. Use python -m app.cli init for existing installations.

CREATE TABLE ti_v1_audit_logs (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	actor_id BIGINT, 
	action VARCHAR(80) NOT NULL, 
	details JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);

CREATE INDEX ix_ti_v1_audit_logs_actor_id ON ti_v1_audit_logs (actor_id);
CREATE INDEX ix_ti_v1_audit_logs_created_at ON ti_v1_audit_logs (created_at);

CREATE TABLE ti_v1_location_cache (
	`key` VARCHAR(64) NOT NULL, 
	result JSON NOT NULL, 
	expires_at DATETIME NOT NULL, 
	PRIMARY KEY (`key`)
);

CREATE INDEX ix_ti_v1_location_cache_expires_at ON ti_v1_location_cache (expires_at);

CREATE TABLE ti_v1_nt_tenders (
	source_id VARCHAR(60) NOT NULL, 
	id BIGINT NOT NULL AUTO_INCREMENT, 
	identity_key VARCHAR(64) NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	external_id VARCHAR(512), 
	reference_no VARCHAR(255), 
	title VARCHAR(1024) NOT NULL, 
	description MEDIUMTEXT NOT NULL, 
	organisation VARCHAR(512), 
	country VARCHAR(80) NOT NULL, 
	state VARCHAR(12), 
	location VARCHAR(512), 
	latitude DOUBLE, 
	longitude DOUBLE, 
	distance_km DOUBLE, 
	distance_min_km DOUBLE, 
	distance_max_km DOUBLE, 
	location_verified BOOL NOT NULL DEFAULT false, 
	location_precision VARCHAR(24), 
	location_details JSON, 
	match_status VARCHAR(24) NOT NULL DEFAULT 'unclassified', 
	match_reason VARCHAR(128), 
	categories JSON NOT NULL, 
	electrical_relevant BOOL, 
	specification_document_count INTEGER, 
	published_at DATETIME, 
	closing_at DATETIME, 
	closing_date DATE, 
	expires_at DATETIME, 
	closing_precision VARCHAR(24), 
	status VARCHAR(20) NOT NULL, 
	tender_url TEXT, 
	documents JSON NOT NULL, 
	raw_payload JSON NOT NULL, 
	last_seen_run_id BIGINT NOT NULL, 
	first_seen_at DATETIME NOT NULL, 
	last_seen_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_nt_source CHECK (source_id = 'nt_tenders'), 
	CONSTRAINT uq_nt_tender_identity UNIQUE (source_id, identity_key)
)ENGINE=InnoDB CHARSET=utf8mb4;

CREATE INDEX ix_nt_closing ON ti_v1_nt_tenders (closing_date);
CREATE INDEX ix_nt_published ON ti_v1_nt_tenders (published_at);
CREATE INDEX ix_nt_seen ON ti_v1_nt_tenders (source_id, last_seen_run_id);
CREATE INDEX ix_nt_status_expiry ON ti_v1_nt_tenders (status, expires_at);

CREATE TABLE ti_v1_rate_buckets (
	`key` VARCHAR(64) NOT NULL, 
	count INTEGER NOT NULL, 
	expires_at DATETIME NOT NULL, 
	PRIMARY KEY (`key`)
);

CREATE INDEX ix_ti_v1_rate_buckets_expires_at ON ti_v1_rate_buckets (expires_at);

CREATE TABLE ti_v1_settings (
	`key` VARCHAR(64) NOT NULL, 
	value JSON NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (`key`)
);


CREATE TABLE ti_v1_sources (
	id VARCHAR(60) NOT NULL, 
	next_fetch_at DATETIME NOT NULL, 
	last_attempt_at DATETIME, 
	last_success_at DATETIME, 
	last_success_run_id BIGINT, 
	active_run_id BIGINT, 
	lease_until DATETIME, 
	last_error VARCHAR(500), 
	feed_etag VARCHAR(512), 
	feed_last_modified VARCHAR(128), 
	feed_url TEXT, 
	last_full_fetch_at DATETIME, 
	consecutive_failures INTEGER NOT NULL DEFAULT '0', 
	last_count INTEGER NOT NULL, 
	PRIMARY KEY (id)
);


CREATE TABLE ti_v1_users (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	email VARCHAR(254) NOT NULL, 
	email_hash VARCHAR(64) NOT NULL, 
	name VARCHAR(120) NOT NULL, 
	password_hash VARCHAR(512) NOT NULL, 
	`role` VARCHAR(32) NOT NULL, 
	active BOOL NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);

CREATE UNIQUE INDEX uq_v2_user_email_hash ON ti_v1_users (email_hash);

CREATE TABLE ti_v1_worker_state (
	id VARCHAR(32) NOT NULL, 
	heartbeat_at DATETIME NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	source_id VARCHAR(60), 
	error VARCHAR(500), 
	PRIMARY KEY (id)
);


CREATE TABLE ti_v1_fetch_runs (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	source_id VARCHAR(60) NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	started_at DATETIME NOT NULL, 
	finished_at DATETIME, 
	error VARCHAR(500), 
	result JSON, 
	PRIMARY KEY (id), 
	FOREIGN KEY(source_id) REFERENCES ti_v1_sources (id)
);

CREATE INDEX ix_v1_runs_source_id ON ti_v1_fetch_runs (source_id, id);

CREATE TABLE ti_v1_nt_tender_history (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	tender_id BIGINT NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	changes JSON NOT NULL, 
	actor_id BIGINT, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tender_id) REFERENCES ti_v1_nt_tenders (id)
)ENGINE=InnoDB CHARSET=utf8mb4;

CREATE INDEX ix_nt_revision_tender_id ON ti_v1_nt_tender_history (tender_id, id);

CREATE TABLE ti_v1_password_resets (
	token_hash VARCHAR(64) NOT NULL, 
	user_id BIGINT NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	PRIMARY KEY (token_hash), 
	FOREIGN KEY(user_id) REFERENCES ti_v1_users (id)
);

CREATE INDEX ix_ti_v1_password_resets_expires_at ON ti_v1_password_resets (expires_at);
CREATE INDEX ix_ti_v1_password_resets_user_id ON ti_v1_password_resets (user_id);

CREATE TABLE ti_v1_tenders (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	source_id VARCHAR(60) NOT NULL, 
	identity_key VARCHAR(64) NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	external_id VARCHAR(512), 
	reference_no VARCHAR(255), 
	title VARCHAR(1024) NOT NULL, 
	description MEDIUMTEXT NOT NULL, 
	organisation VARCHAR(512), 
	country VARCHAR(80) NOT NULL, 
	state VARCHAR(12), 
	location VARCHAR(512), 
	latitude DOUBLE, 
	longitude DOUBLE, 
	distance_km DOUBLE, 
	distance_min_km DOUBLE, 
	distance_max_km DOUBLE, 
	location_verified BOOL NOT NULL DEFAULT false, 
	location_precision VARCHAR(24), 
	location_details JSON, 
	match_status VARCHAR(24) NOT NULL DEFAULT 'unclassified', 
	match_reason VARCHAR(128), 
	categories JSON NOT NULL, 
	electrical_relevant BOOL, 
	specification_document_count INTEGER, 
	published_at DATETIME, 
	closing_at DATETIME, 
	closing_date DATE, 
	expires_at DATETIME, 
	closing_precision VARCHAR(24), 
	status VARCHAR(20) NOT NULL, 
	tender_url TEXT, 
	documents JSON NOT NULL, 
	raw_payload JSON NOT NULL, 
	last_seen_run_id BIGINT NOT NULL, 
	first_seen_at DATETIME NOT NULL, 
	last_seen_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_v1_tender_identity UNIQUE (source_id, identity_key), 
	FOREIGN KEY(source_id) REFERENCES ti_v1_sources (id)
);

CREATE INDEX ix_v1_tender_closing ON ti_v1_tenders (closing_date);
CREATE INDEX ix_v1_tender_match_id ON ti_v1_tenders (match_status, id);
CREATE INDEX ix_v1_tender_reference ON ti_v1_tenders (reference_no(191));
CREATE INDEX ix_v1_tender_seen ON ti_v1_tenders (source_id, last_seen_run_id);
CREATE INDEX ix_v1_tender_source_id ON ti_v1_tenders (source_id, id);
CREATE INDEX ix_v1_tender_state_id ON ti_v1_tenders (state, id);
CREATE INDEX ix_v1_tender_status_expiry ON ti_v1_tenders (status, expires_at);
CREATE INDEX ix_v2_tender_electrical_id ON ti_v1_tenders (electrical_relevant, id);

CREATE TABLE ti_v1_user_sessions (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	user_id BIGINT NOT NULL, 
	access_hash VARCHAR(64) NOT NULL, 
	access_expires_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES ti_v1_users (id), 
	UNIQUE (access_hash)
);

CREATE INDEX ix_ti_v1_user_sessions_expires_at ON ti_v1_user_sessions (expires_at);
CREATE INDEX ix_ti_v1_user_sessions_user_id ON ti_v1_user_sessions (user_id);

CREATE TABLE ti_v1_favourites (
	user_id BIGINT NOT NULL, 
	tender_id BIGINT NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (user_id, tender_id), 
	FOREIGN KEY(user_id) REFERENCES ti_v1_users (id), 
	FOREIGN KEY(tender_id) REFERENCES ti_v1_tenders (id)
);


CREATE TABLE ti_v1_opportunities (
	tender_id BIGINT NOT NULL, 
	workflow VARCHAR(24) NOT NULL, 
	previous_workflow VARCHAR(24), 
	overrides JSON NOT NULL, 
	opening_override DATETIME, 
	expiry_override DATETIME, 
	submitted_at DATETIME, 
	submission_snapshot JSON, 
	submitted_by BIGINT, 
	updated_by BIGINT, 
	updated_at DATETIME NOT NULL, 
	version INTEGER NOT NULL, 
	PRIMARY KEY (tender_id), 
	FOREIGN KEY(tender_id) REFERENCES ti_v1_tenders (id), 
	FOREIGN KEY(submitted_by) REFERENCES ti_v1_users (id), 
	FOREIGN KEY(updated_by) REFERENCES ti_v1_users (id)
);

CREATE INDEX ix_opp_workflow_id ON ti_v1_opportunities (workflow, tender_id);

CREATE TABLE ti_v1_refresh_grants (
	token_hash VARCHAR(64) NOT NULL, 
	session_id BIGINT NOT NULL, 
	consumed_at DATETIME, 
	PRIMARY KEY (token_hash), 
	FOREIGN KEY(session_id) REFERENCES ti_v1_user_sessions (id) ON DELETE CASCADE
);

CREATE INDEX ix_ti_v1_refresh_grants_session_id ON ti_v1_refresh_grants (session_id);

CREATE TABLE ti_v1_tender_history (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	tender_id BIGINT NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	actor_id BIGINT, 
	changes JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tender_id) REFERENCES ti_v1_tenders (id)
);

CREATE INDEX ix_v2_revision_tender_id ON ti_v1_tender_history (tender_id, id);

CREATE TABLE ti_v1_tender_supplements (
	tender_id BIGINT NOT NULL, 
	data JSON NOT NULL, 
	updated_by BIGINT NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (tender_id), 
	FOREIGN KEY(tender_id) REFERENCES ti_v1_tenders (id), 
	FOREIGN KEY(updated_by) REFERENCES ti_v1_users (id)
);


