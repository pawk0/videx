-- Schema of a catalog at the last Alembic revision (0001, Videx 0.13), for the upgrade test.
CREATE TABLE alembic_version (
	version_num VARCHAR(32) NOT NULL, 
	CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);
CREATE TABLE videos (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	name TEXT NOT NULL, 
	notes TEXT, 
	clip_classification TEXT NOT NULL, 
	source_video_id INTEGER, 
	revision INTEGER NOT NULL, 
	CONSTRAINT ck_videos_name_nonblank CHECK (length(trim(name)) > 0), 
	CONSTRAINT ck_videos_clip_classification CHECK (clip_classification IN ('unknown', 'clip', 'not_clip')), 
	CONSTRAINT ck_videos_source_requires_clip CHECK (source_video_id IS NULL OR clip_classification = 'clip'), 
	CONSTRAINT ck_videos_source_not_self CHECK (source_video_id IS NULL OR source_video_id <> id), 
	CONSTRAINT ck_videos_revision_positive CHECK (revision >= 1), 
	CONSTRAINT fk_videos_source_video_id_videos FOREIGN KEY(source_video_id) REFERENCES videos (id) ON DELETE RESTRICT
);
CREATE INDEX ix_videos_source_video_id ON videos (source_video_id);
CREATE TABLE video_components (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	video_id INTEGER NOT NULL, 
	component_video_id INTEGER NOT NULL, 
	position BIGINT NOT NULL, 
	notes TEXT, 
	CONSTRAINT uq_video_components_position UNIQUE (video_id, position), 
	CONSTRAINT ck_video_components_not_self CHECK (video_id <> component_video_id), 
	CONSTRAINT ck_video_components_position_nonnegative CHECK (position >= 0), 
	CONSTRAINT fk_video_components_video_id_videos FOREIGN KEY(video_id) REFERENCES videos (id) ON DELETE CASCADE, 
	CONSTRAINT fk_video_components_component_video_id_videos FOREIGN KEY(component_video_id) REFERENCES videos (id) ON DELETE RESTRICT
);
CREATE INDEX ix_video_components_component_video_id ON video_components (component_video_id);
CREATE TABLE files (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	video_id INTEGER, 
	hash_algorithm TEXT, 
	full_hash TEXT, 
	byte_size BIGINT, 
	assessment TEXT NOT NULL, 
	derivation_type TEXT, 
	notes TEXT, 
	flaws TEXT, 
	duration_us BIGINT, 
	container TEXT, 
	video_codec TEXT, 
	width BIGINT, 
	height BIGINT, 
	scan_type TEXT, 
	bitrate_bps BIGINT, 
	revision INTEGER NOT NULL, 
	CONSTRAINT ck_files_hash_paired CHECK ((hash_algorithm IS NULL) = (full_hash IS NULL)), 
	CONSTRAINT ck_files_algorithm CHECK (hash_algorithm IS NULL OR hash_algorithm = 'blake3'), 
	CONSTRAINT ck_files_full_hash_format CHECK (full_hash IS NULL OR (length(full_hash) = 64 AND full_hash NOT GLOB '*[^0-9a-f]*')), 
	CONSTRAINT ck_files_byte_size_nonnegative CHECK (byte_size IS NULL OR byte_size >= 0), 
	CONSTRAINT ck_files_assessment CHECK (assessment IN ('unreviewed', 'kept', 'needs_upgrade', 'superseded', 'rejected')), 
	CONSTRAINT ck_files_derivation_type CHECK (derivation_type IS NULL OR derivation_type IN ('reencode', 'remux', 'clip_extraction', 'assembly', 'other_unknown')), 
	CONSTRAINT ck_files_duration_nonnegative CHECK (duration_us IS NULL OR duration_us >= 0), 
	CONSTRAINT ck_files_container CHECK (container IS NULL OR length(trim(container)) > 0), 
	CONSTRAINT ck_files_video_codec CHECK (video_codec IS NULL OR length(trim(video_codec)) > 0), 
	CONSTRAINT ck_files_dimensions_paired CHECK ((width IS NULL) = (height IS NULL)), 
	CONSTRAINT ck_files_dimensions_positive CHECK (width IS NULL OR (width > 0 AND height > 0)), 
	CONSTRAINT ck_files_scan_type CHECK (scan_type IS NULL OR scan_type IN ('progressive', 'interlaced')), 
	CONSTRAINT ck_files_bitrate_positive CHECK (bitrate_bps IS NULL OR bitrate_bps > 0), 
	CONSTRAINT ck_files_revision_positive CHECK (revision >= 1), 
	CONSTRAINT uq_files_fingerprint UNIQUE (hash_algorithm, full_hash, byte_size), 
	CONSTRAINT fk_files_video_id_videos FOREIGN KEY(video_id) REFERENCES videos (id) ON DELETE RESTRICT
);
CREATE INDEX ix_files_video_id ON files (video_id);
CREATE INDEX ix_files_assessment ON files (assessment);
CREATE INDEX ix_files_duration_us ON files (duration_us);
CREATE TABLE file_parents (
	child_file_id INTEGER NOT NULL, 
	parent_file_id INTEGER NOT NULL, 
	CONSTRAINT pk_file_parents PRIMARY KEY (child_file_id, parent_file_id), 
	CONSTRAINT ck_file_parents_not_self CHECK (child_file_id <> parent_file_id), 
	CONSTRAINT fk_file_parents_child_file_id_files FOREIGN KEY(child_file_id) REFERENCES files (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_file_parents_parent_file_id_files FOREIGN KEY(parent_file_id) REFERENCES files (id) ON DELETE RESTRICT
);
CREATE INDEX ix_file_parents_parent_file_id ON file_parents (parent_file_id);
CREATE TABLE origins (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	kind TEXT NOT NULL, 
	value TEXT NOT NULL, 
	CONSTRAINT ck_origins_kind CHECK (kind IN ('website', 'url', 'magnet')), 
	CONSTRAINT ck_origins_value_trimmed CHECK (length(value) > 0 AND value = trim(value)), 
	CONSTRAINT uq_origins_locator UNIQUE (kind, value)
);
CREATE TABLE file_origins (
	file_id INTEGER NOT NULL, 
	origin_id INTEGER NOT NULL, 
	label TEXT, 
	notes TEXT, 
	added_at BIGINT NOT NULL, 
	CONSTRAINT pk_file_origins PRIMARY KEY (file_id, origin_id), 
	CONSTRAINT fk_file_origins_file_id_files FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE, 
	CONSTRAINT fk_file_origins_origin_id_origins FOREIGN KEY(origin_id) REFERENCES origins (id) ON DELETE RESTRICT
);
CREATE INDEX ix_file_origins_origin_id ON file_origins (origin_id);
CREATE TABLE file_filenames (
	file_id INTEGER NOT NULL, 
	filename TEXT NOT NULL, 
	CONSTRAINT pk_file_filenames PRIMARY KEY (file_id, filename), 
	CONSTRAINT ck_file_filenames_filename_nonempty CHECK (length(filename) > 0), 
	CONSTRAINT fk_file_filenames_file_id_files FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE
);
CREATE TABLE file_origin_filenames (
	file_id INTEGER NOT NULL, 
	origin_id INTEGER NOT NULL, 
	filename TEXT NOT NULL, 
	CONSTRAINT pk_file_origin_filenames PRIMARY KEY (file_id, origin_id, filename), 
	CONSTRAINT fk_file_origin_filenames_association FOREIGN KEY(file_id, origin_id) REFERENCES file_origins (file_id, origin_id) ON DELETE CASCADE, 
	CONSTRAINT fk_file_origin_filenames_filename FOREIGN KEY(file_id, filename) REFERENCES file_filenames (file_id, filename) ON DELETE CASCADE
);
CREATE INDEX ix_file_origin_filenames_file_filename ON file_origin_filenames (file_id, filename);
CREATE TABLE rename_events (
	event_id TEXT NOT NULL, 
	file_id INTEGER NOT NULL, 
	previous_filename TEXT NOT NULL, 
	new_filename TEXT NOT NULL, 
	completed_at BIGINT NOT NULL, 
	CONSTRAINT pk_rename_events PRIMARY KEY (event_id), 
	CONSTRAINT ck_rename_events_previous_nonempty CHECK (length(previous_filename) > 0), 
	CONSTRAINT ck_rename_events_new_nonempty CHECK (length(new_filename) > 0), 
	CONSTRAINT ck_rename_events_names_differ CHECK (previous_filename <> new_filename), 
	CONSTRAINT fk_rename_events_file_id_files FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE
);
CREATE INDEX ix_rename_events_history ON rename_events (file_id, completed_at, event_id);
CREATE TABLE operation_receipts (
	operation_id TEXT NOT NULL, 
	operation_kind TEXT NOT NULL, 
	request_digest TEXT NOT NULL, 
	result_json TEXT NOT NULL, 
	CONSTRAINT pk_operation_receipts PRIMARY KEY (operation_id)
);
CREATE TABLE browser_sessions (
	token_digest TEXT NOT NULL, 
	credential_generation TEXT NOT NULL, 
	created_at BIGINT NOT NULL, 
	expires_at BIGINT NOT NULL, 
	CONSTRAINT pk_browser_sessions PRIMARY KEY (token_digest), 
	CONSTRAINT ck_browser_sessions_expiry_after_creation CHECK (expires_at > created_at)
);
CREATE INDEX ix_browser_sessions_expires_at ON browser_sessions (expires_at);
INSERT INTO alembic_version VALUES ('0001');
