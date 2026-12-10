-- Reference only: python -m app.cli init creates these V1 tables.

-- Fresh schema; do not run this on an existing schema without checking.

CREATE TABLE ti_v1_sources (
	id VARCHAR(60) NOT NULL, 
	next_fetch_at DATETIME NOT NULL, 
	last_attempt_at DATETIME, 
	last_success_at DATETIME, 
	last_success_run_id BIGINT, 
	active_run_id BIGINT, 
	lease_until DATETIME, 
	last_error VARCHAR(500), 
	last_count INTEGER NOT NULL, 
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
	categories JSON NOT NULL, 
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

CREATE INDEX ix_v1_tender_reference ON ti_v1_tenders (reference_no);

CREATE INDEX ix_v1_tender_seen ON ti_v1_tenders (source_id, last_seen_run_id);

CREATE INDEX ix_v1_tender_source_id ON ti_v1_tenders (source_id, id);

CREATE INDEX ix_v1_tender_state_id ON ti_v1_tenders (state, id);

CREATE INDEX ix_v1_tender_status_expiry ON ti_v1_tenders (status, expires_at);
