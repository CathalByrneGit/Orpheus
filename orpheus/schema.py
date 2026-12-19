"""The schema, as an ordered list of migrations.

Ported from the R implementation statement for statement, so a store created
by either reads correctly under the other. The migration table records what
has run, so an existing store upgrades in place rather than being rebuilt.

Every table here is deliberate; the ones worth knowing before reading the rest
of the package are `provenance` (the immutable record of what the machine
said), `edit_history` (append-only, ordered by a monotonic seq and never by
time), and `instance_index` (the cross-type lookup the per-type instance
tables hang off).
"""

from __future__ import annotations

MIGRATIONS: list[dict] = [
    {
        "version": 1,
        "name": 'core',
        "statements": [
            """CREATE TABLE IF NOT EXISTS actors (
    actor_id         TEXT PRIMARY KEY,
    display_name     TEXT NOT NULL,
    email            TEXT,
    idp              TEXT,
    external_id      TEXT,
    departments_json TEXT,
    is_admin         INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    disabled_at      TEXT
    )""",
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_actors_external
    ON actors (idp, external_id) WHERE external_id IS NOT NULL""",
            """CREATE TABLE IF NOT EXISTS actor_tokens (
    token_id   TEXT PRIMARY KEY,
    actor_id   TEXT NOT NULL REFERENCES actors(actor_id),
    token_hash TEXT NOT NULL UNIQUE,
    label      TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT
    )""",
            """CREATE INDEX IF NOT EXISTS idx_tokens_actor ON actor_tokens (actor_id)""",
            """CREATE TABLE IF NOT EXISTS documents (
    document_id     TEXT PRIMARY KEY,
    filename        TEXT NOT NULL,
    file_hash       TEXT NOT NULL,
    mime_type       TEXT,
    byte_size       INTEGER,
    storage_path    TEXT,
    n_pages         INTEGER,
    text_source     TEXT,
    doc_type        TEXT,
    sector          TEXT,
    jurisdiction    TEXT,
    classification_source     TEXT,
    classification_confidence REAL,
    classification_status     TEXT,
    date_added      TEXT NOT NULL,
    created_by      TEXT REFERENCES actors(actor_id),
    visibility      TEXT NOT NULL DEFAULT 'private',
    review_status   TEXT NOT NULL DEFAULT 'unreviewed',
    reviewed_by     TEXT REFERENCES actors(actor_id),
    reviewed_at     TEXT
    )""",
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_hash ON documents (file_hash)""",
            """CREATE TABLE IF NOT EXISTS document_pages (
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    page_no     INTEGER NOT NULL,
    text        TEXT,
    text_source TEXT,
    image_path  TEXT,
    char_count  INTEGER,
    PRIMARY KEY (document_id, page_no)
    )""",
            """CREATE TABLE IF NOT EXISTS document_shares (
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    actor_id    TEXT NOT NULL REFERENCES actors(actor_id),
    role        TEXT NOT NULL,
    granted_by  TEXT REFERENCES actors(actor_id),
    granted_at  TEXT NOT NULL,
    PRIMARY KEY (document_id, actor_id)
    )""",
            """CREATE TABLE IF NOT EXISTS bundles (
    bundle_id      TEXT NOT NULL,
    bundle_version TEXT NOT NULL,
    bundle_json    TEXT NOT NULL,
    stage          TEXT NOT NULL DEFAULT 'production',
    created_at     TEXT NOT NULL,
    created_by     TEXT REFERENCES actors(actor_id),
    is_active      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bundle_id, bundle_version)
    )""",
            """CREATE TABLE IF NOT EXISTS instance_index (
    instance_id TEXT PRIMARY KEY,
    type_id     TEXT NOT NULL,
    table_name  TEXT NOT NULL,
    document_id TEXT REFERENCES documents(document_id),
    created_at  TEXT NOT NULL
    )""",
            """CREATE INDEX IF NOT EXISTS idx_instance_index_doc ON instance_index (document_id)""",
            """CREATE INDEX IF NOT EXISTS idx_instance_index_type ON instance_index (type_id)""",
            """CREATE TABLE IF NOT EXISTS edges (
    edge_id          TEXT PRIMARY KEY,
    from_instance_id TEXT NOT NULL,
    to_instance_id   TEXT NOT NULL,
    link_type_id     TEXT NOT NULL,
    document_id      TEXT REFERENCES documents(document_id),
    evidence         TEXT,
    source           TEXT NOT NULL,
    confidence       REAL NOT NULL,
    status           TEXT NOT NULL DEFAULT 'unconfirmed',
    amended_by       TEXT REFERENCES actors(actor_id),
    amended_at       TEXT,
    created_at       TEXT NOT NULL
    )""",
            """CREATE INDEX IF NOT EXISTS idx_edges_from ON edges (from_instance_id)""",
            """CREATE INDEX IF NOT EXISTS idx_edges_to ON edges (to_instance_id)""",
            """CREATE INDEX IF NOT EXISTS idx_edges_doc ON edges (document_id)""",
            """CREATE TABLE IF NOT EXISTS provenance (
    provenance_id TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    document_id   TEXT REFERENCES documents(document_id),
    source_label  TEXT,
    page_no       INTEGER,
    excerpt       TEXT,
    confidence    REAL,
    created_at    TEXT NOT NULL
    )""",
            """CREATE INDEX IF NOT EXISTS idx_provenance_instance ON provenance (instance_id)""",
            """CREATE TABLE IF NOT EXISTS concept_evaluations (
    evaluation_id       TEXT PRIMARY KEY,
    concept_id          TEXT NOT NULL,
    concept_version     INTEGER,
    concept_scope       TEXT,
    kind                TEXT NOT NULL,
    scope               TEXT NOT NULL,
    target_document_id  TEXT REFERENCES documents(document_id),
    result              TEXT,
    corpus_context_used TEXT,
    resolution_quality  TEXT,
    source              TEXT NOT NULL,
    confidence          REAL,
    status              TEXT NOT NULL DEFAULT 'unconfirmed',
    amended_by          TEXT REFERENCES actors(actor_id),
    amended_at          TEXT,
    generated_at        TEXT NOT NULL,
    generated_by        TEXT REFERENCES actors(actor_id),
    stale               INTEGER NOT NULL DEFAULT 0,
    stale_reason        TEXT
    )""",
            """CREATE INDEX IF NOT EXISTS idx_evals_doc ON concept_evaluations (target_document_id)""",
            """CREATE TABLE IF NOT EXISTS concept_evaluation_dependencies (
    evaluation_id TEXT NOT NULL REFERENCES concept_evaluations(evaluation_id),
    instance_id   TEXT NOT NULL,
    PRIMARY KEY (evaluation_id, instance_id)
    )""",
            """CREATE INDEX IF NOT EXISTS idx_eval_deps_instance
    ON concept_evaluation_dependencies (instance_id)""",
            """CREATE TABLE IF NOT EXISTS edit_history (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    id             TEXT NOT NULL UNIQUE,
    table_name     TEXT NOT NULL,
    row_id         TEXT NOT NULL,
    document_id    TEXT,
    action         TEXT NOT NULL,
    previous_value TEXT,
    new_value      TEXT,
    edited_by      TEXT REFERENCES actors(actor_id),
    edited_at      TEXT NOT NULL,
    note           TEXT
    )""",
            """CREATE INDEX IF NOT EXISTS idx_edit_history_row ON edit_history (table_name, row_id)""",
            """CREATE INDEX IF NOT EXISTS idx_edit_history_doc ON edit_history (document_id)""",
            """CREATE TABLE IF NOT EXISTS schema_amendments (
    amendment_id   TEXT PRIMARY KEY,
    document_id    TEXT REFERENCES documents(document_id),
    amendment_type TEXT NOT NULL,
    type_id        TEXT,
    property_id    TEXT,
    observed_value TEXT,
    inferred_type  TEXT,
    rationale      TEXT,
    occurrences    INTEGER NOT NULL DEFAULT 1,
    status         TEXT NOT NULL DEFAULT 'pending',
    proposed_at    TEXT NOT NULL,
    reviewed_by    TEXT REFERENCES actors(actor_id),
    reviewed_at    TEXT,
    review_note    TEXT
    )""",
            """CREATE INDEX IF NOT EXISTS idx_schema_amendments_status
    ON schema_amendments (status)""",
            """CREATE TABLE IF NOT EXISTS extraction_runs (
    run_id       TEXT PRIMARY KEY,
    document_id  TEXT NOT NULL REFERENCES documents(document_id),
    tier         TEXT NOT NULL,
    actor_id     TEXT REFERENCES actors(actor_id),
    bundle_id    TEXT,
    bundle_version TEXT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL,
    n_entities   INTEGER DEFAULT 0,
    n_edges      INTEGER DEFAULT 0,
    n_amendments INTEGER DEFAULT 0,
    error        TEXT
    )""",
            """CREATE TABLE IF NOT EXISTS llm_calls (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id      TEXT NOT NULL UNIQUE,
    document_id  TEXT REFERENCES documents(document_id),
    actor_id     TEXT REFERENCES actors(actor_id),
    tier         TEXT NOT NULL,
    provider     TEXT,
    model        TEXT,
    purpose      TEXT,
    prompt_chars INTEGER,
    excerpt_only INTEGER,
    payload_digest TEXT,
    created_at   TEXT NOT NULL,
    error        TEXT
    )""",
            """CREATE INDEX IF NOT EXISTS idx_llm_calls_doc ON llm_calls (document_id)""",
            """CREATE TABLE IF NOT EXISTS org_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_by TEXT REFERENCES actors(actor_id),
    updated_at TEXT
    )""",
        ],
    },
    {
        "version": 2,
        "name": 'provenance_source',
        "statements": [
            """ALTER TABLE provenance ADD COLUMN source TEXT""",
        ],
    },
    {
        "version": 3,
        "name": "concepts_native",
        # These five tables were created by conceptR, an external R package, and
        # so were absent from the R migrations even though the store depended on
        # them. In Python there is no conceptR: Orpheus owns the versioned-concept
        # machinery, which means it also owns the schema. IF NOT EXISTS keeps a
        # store that conceptR already built upgradeable in place.
        #
        # One thing changed in the move. conceptR's
        # cpt_add_score_component(version = NULL) documented its default as "use
        # whichever version is active at evaluation time", but version is NOT NULL
        # and part of the primary key, so that default could never insert. Here a
        # component always pins a concrete version, which is the better behaviour
        # anyway: a score records which concept version produced it.
        "statements": [
            """CREATE TABLE IF NOT EXISTS concept_definitions (
    concept_id      TEXT    NOT NULL,
    object_type_id  TEXT    NOT NULL,
    description     TEXT,
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (concept_id)
    )""",
            """CREATE TABLE IF NOT EXISTS concept_versions (
    concept_id            TEXT    NOT NULL,
    scope                 TEXT    NOT NULL,
    version               INTEGER NOT NULL,
    sql_expr              TEXT    NOT NULL,
    status                TEXT    NOT NULL DEFAULT 'draft',
    stage                 TEXT    NOT NULL DEFAULT 'development',
    rationale             TEXT,
    source_standard       TEXT,
    template_id           TEXT,
    parameter_values_json TEXT,
    created_at            TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    activated_at          TIMESTAMP,
    deprecated_at         TIMESTAMP,
    PRIMARY KEY (concept_id, scope, version)
    )""",
            """CREATE TABLE IF NOT EXISTS concept_templates (
    template_id     TEXT    NOT NULL,
    object_type_id  TEXT    NOT NULL,
    base_sql_expr   TEXT    NOT NULL,
    parameters_json TEXT    NOT NULL,
    source_standard TEXT,
    description     TEXT,
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (template_id)
    )""",
            """CREATE TABLE IF NOT EXISTS composite_scores (
    score_id        TEXT    NOT NULL,
    object_type_id  TEXT    NOT NULL,
    description     TEXT,
    aggregation     TEXT    NOT NULL DEFAULT 'weighted_sum',
    thresholds_json TEXT,
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (score_id)
    )""",
            """CREATE TABLE IF NOT EXISTS composite_score_components (
    score_id    TEXT    NOT NULL,
    concept_id  TEXT    NOT NULL,
    scope       TEXT    NOT NULL,
    version     INTEGER NOT NULL,
    weight      REAL    NOT NULL DEFAULT 1.0,
    PRIMARY KEY (score_id, concept_id, scope, version)
    )""",
            """CREATE INDEX IF NOT EXISTS idx_concept_versions_active
    ON concept_versions (concept_id, scope, status)""",
        ],
    },
    {
        "version": 4,
        "name": "provenance_grounding",
        "statements": [
            # Where the excerpt was found, and how well it matched.
            #
            # The confidence column already carried the *consequence* of
            # grounding -- a quotation the document does not contain lands at
            # `inferred`. It did not carry the *cause*, so "0.5 because the
            # model could not be located" and "0.5 because the model said so"
            # were indistinguishable afterwards. Separating them is the whole
            # question a corpus run exists to answer: how often does this model
            # invent a quotation?
            #
            # NULL alignment means ungrounded, which is align.py's own
            # vocabulary rather than a new one.
            "ALTER TABLE provenance ADD COLUMN alignment TEXT",
            # The exact span, not a phrase to go looking for. A reading UI
            # highlights from these; searching for the excerpt string again
            # finds the wrong occurrence whenever a document repeats itself.
            "ALTER TABLE provenance ADD COLUMN char_start INTEGER",
            "ALTER TABLE provenance ADD COLUMN char_end INTEGER",
            "CREATE INDEX IF NOT EXISTS idx_provenance_alignment "
            "ON provenance (alignment)",
        ],
    },
    {
        "version": 5,
        "name": "recompute_naive_keys",
        # `naive_key` stripped "group" and "holdings" anywhere in a name, and
        # they are not legal forms -- they are name components, and they denote
        # a *different legal entity* in a corporate structure. "Kestrel Medical
        # Group" and "Kestrel Medical Ltd" therefore shared a key, as did
        # "Ardmore Holdings plc" and "Ardmore Ltd".
        #
        # A false merge is worse than the false split this function is
        # documented as having. A split leaves two rows a person can join; a
        # merge combines two organisations and leaves nothing to notice. Stored
        # keys are recomputed here so an existing store stops matching on the
        # old basis rather than carrying it forward invisibly.
        "run": lambda store: _recompute_naive_keys(store),
    },
    {
        "version": 6,
        "name": "entities",
        "statements": [
            # An entity is the thing itself; an instance row is one *mention* of
            # it in one document. Everything before this was mentions only, and
            # two documents naming one company were two rows joined by a key
            # computed from the spelling.
            #
            # The split is what turns the store into something reusable. A wiki
            # page for a company is a projection of this table plus its
            # mentions, so every line on it points at a document, a page and an
            # excerpt, and says whether a person has checked it. A page of
            # uncited assertions is worth nothing downstream; this one cannot
            # be written.
            """
            CREATE TABLE IF NOT EXISTS entities (
                entity_id      TEXT PRIMARY KEY,
                type_id        TEXT NOT NULL,
                canonical_name TEXT NOT NULL,
                naive_key      TEXT,
                description    TEXT,
                source         TEXT NOT NULL,
                confidence     REAL NOT NULL,
                status         TEXT NOT NULL DEFAULT 'unconfirmed',
                -- Set when this entity was merged into another. The row stays,
                -- so a link made before the merge still resolves and the merge
                -- itself can be read back.
                merged_into    TEXT REFERENCES entities(entity_id),
                created_at     TEXT NOT NULL,
                created_by     TEXT REFERENCES actors(actor_id),
                amended_by     TEXT REFERENCES actors(actor_id),
                amended_at     TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_entities_key ON entities (naive_key)",
            "CREATE INDEX IF NOT EXISTS idx_entities_type ON entities (type_id)",
            "CREATE INDEX IF NOT EXISTS idx_entities_merged ON entities (merged_into)",

            # Which mentions belong to which entity, and on what grounds.
            # `basis` is the evidence for the link, not a confidence score:
            # `identifier` is a stated registration number matching exactly,
            # `naive_key` is a normalised name, `human` is a person saying so.
            # They are not interchangeable and the difference has to survive.
            """
            CREATE TABLE IF NOT EXISTS entity_mentions (
                entity_id   TEXT NOT NULL REFERENCES entities(entity_id),
                instance_id TEXT NOT NULL,
                document_id TEXT REFERENCES documents(document_id),
                basis       TEXT NOT NULL,
                confidence  REAL NOT NULL,
                status      TEXT NOT NULL DEFAULT 'unconfirmed',
                linked_by   TEXT REFERENCES actors(actor_id),
                linked_at   TEXT NOT NULL,
                -- Unlinking is not deletion. A link a person removed is
                -- evidence about how well matching works, which is the same
                -- reason a rejected instance is kept.
                unlinked_at TEXT,
                unlinked_by TEXT REFERENCES actors(actor_id),
                note        TEXT,
                PRIMARY KEY (entity_id, instance_id)
            )
            """,
            # One mention belongs to at most one entity at a time. Enforced by
            # the database rather than by convention, because a mention on two
            # wiki pages is two pages claiming the same evidence and nothing
            # would notice. Partial, so an unlinked row does not block a relink.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_entity_mentions_one_home "
            "ON entity_mentions (instance_id) WHERE unlinked_at IS NULL",
            "CREATE INDEX IF NOT EXISTS idx_entity_mentions_entity "
            "ON entity_mentions (entity_id)",
            "CREATE INDEX IF NOT EXISTS idx_entity_mentions_doc "
            "ON entity_mentions (document_id)",
        ],
    },
    {
        "version": 7,
        "name": "tensions",
        "statements": [
            # Every review verb in the store so far resolves *towards*
            # agreement: confirm, amend, reject. That is the right shape for
            # "was the machine right", and the wrong shape for "these two
            # documents disagree and both are correct". Without somewhere to
            # put the second, an entity page renders two confirmed mentions
            # that contradict each other side by side, in the same voice, and
            # reads as though they agree. The disagreement is usually the part
            # worth knowing.
            #
            # A tension is not uncertainty -- `confidence` is already the
            # uncertainty axis, five levels of it. A tension is a conflict
            # somebody *verified*. So `accepted` is a perfectly good place for
            # one to stay: it means a person looked, and the conflict is real.
            """
            CREATE TABLE IF NOT EXISTS tensions (
                tension_id   TEXT PRIMARY KEY,
                scope        TEXT NOT NULL,
                subject_id   TEXT,
                kind         TEXT NOT NULL,
                property_id  TEXT,
                summary      TEXT NOT NULL,
                detail       TEXT,
                status       TEXT NOT NULL DEFAULT 'open',
                resolution   TEXT,
                source       TEXT NOT NULL,
                confidence   REAL NOT NULL,
                raised_by    TEXT REFERENCES actors(actor_id),
                raised_at    TEXT NOT NULL,
                settled_by   TEXT REFERENCES actors(actor_id),
                settled_at   TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_tensions_subject "
            "ON tensions (scope, subject_id)",
            "CREATE INDEX IF NOT EXISTS idx_tensions_status ON tensions (status)",

            # The sides of the argument, each an instance that carries
            # provenance. Two of them at minimum, enforced in `tensions.py`.
            #
            # This is the same rule as the entity page: a claim with no mention
            # behind it cannot be written. Without it a tension is an opinion,
            # and a store full of unfalsifiable opinions is exactly what the
            # provenance model exists to prevent.
            """
            CREATE TABLE IF NOT EXISTS tension_sides (
                tension_id  TEXT NOT NULL REFERENCES tensions(tension_id),
                instance_id TEXT NOT NULL,
                document_id TEXT REFERENCES documents(document_id),
                position    TEXT,
                PRIMARY KEY (tension_id, instance_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_tension_sides_instance "
            "ON tension_sides (instance_id)",
        ],
    },
    {
        "version": 8,
        "name": "reading_companion",
        "statements": [
            # A batch extraction is a deliberate act over a whole document, and
            # its output is a review queue somebody asked for. A companion
            # firing as a person reads produces proposals nobody asked for,
            # most of which will be ignored.
            #
            # Landing those as `unconfirmed` instances would do three things,
            # each quietly: flood the review queue with work nobody requested,
            # let `propose_entities()` build wiki pages out of guesses nobody
            # looked at, and -- worst -- pollute `extraction_quality` with
            # proposals that were never reviewed. That last one is the number
            # Phase 1 turns on, so a suggestion must not be an extraction until
            # a person says it is.
            #
            # Accepting writes the instance through the same `insert_instance`
            # and `write_provenance` path a batch pass uses, so there is still
            # exactly one way an instance comes into being.
            """
            CREATE TABLE IF NOT EXISTS suggestions (
                suggestion_id   TEXT PRIMARY KEY,
                document_id     TEXT NOT NULL REFERENCES documents(document_id),
                page_no         INTEGER,
                type_id         TEXT NOT NULL,
                properties_json TEXT,
                excerpt         TEXT,
                char_start      INTEGER,
                char_end        INTEGER,
                alignment       TEXT,
                engine          TEXT NOT NULL,
                source          TEXT NOT NULL,
                confidence      REAL NOT NULL,
                -- What makes re-reading a page bearable. Without it, scrolling
                -- back re-offers everything already dismissed, and the
                -- companion becomes something to be closed.
                fingerprint     TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'offered',
                instance_id     TEXT,
                suggested_at    TEXT NOT NULL,
                decided_by      TEXT REFERENCES actors(actor_id),
                decided_at      TEXT,
                note            TEXT
            )
            """,
            # One live offer per distinct finding per document. Partial, so a
            # dismissed suggestion does not block the same finding being
            # offered again after the text is re-extracted differently.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_suggestions_live "
            "ON suggestions (document_id, fingerprint) WHERE status = 'offered'",
            "CREATE INDEX IF NOT EXISTS idx_suggestions_page "
            "ON suggestions (document_id, page_no, status)",

            # Which passages a person has actually been through, and with what.
            # A different fact from "findings exist on this page": a page read
            # and found to contain nothing is not the same as a page nobody has
            # opened, and only this table can tell them apart. It is what makes
            # "we went through this together" checkable rather than a feeling.
            """
            CREATE TABLE IF NOT EXISTS reading_passages (
                document_id TEXT NOT NULL REFERENCES documents(document_id),
                page_no     INTEGER NOT NULL,
                actor_id    TEXT REFERENCES actors(actor_id),
                engine      TEXT NOT NULL,
                n_suggested INTEGER NOT NULL DEFAULT 0,
                first_read  TEXT NOT NULL,
                last_read   TEXT NOT NULL,
                n_reads     INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (document_id, page_no, actor_id, engine)
            )
            """,
        ],
    },
    {
        "version": 9,
        "name": "question_reviews",
        "statements": [
            # A question the corpus raises is *computed*, not stored -- derived
            # from the graph every run. Without this table a reviewer's
            # judgement has nowhere to live: the same questions come back every
            # time, and "I looked, it is a specialist supplier everybody in this
            # market uses" is something a person has to remember rather than
            # something the store knows.
            #
            # `standing` is the load-bearing state. It is how somebody says
            # *this one is real and it stays on the list* -- the role `accepted`
            # plays for a tension, and the difference between a feature that
            # informs a decision and one that only ever redisplays the same
            # list. `explained` is the ordinary outcome and is not a dismissal:
            # it records the innocent account so nobody rediscovers it.
            #
            # Keyed on a fingerprint of the question -- its kind plus the pages
            # involved -- because there is no row to key on. The chain is
            # digested alongside so a judgement does not silently survive the
            # evidence changing underneath it; that is `stale`, the mechanism
            # concept evaluations already use.
            """
            CREATE TABLE IF NOT EXISTS question_reviews (
                review_id     TEXT PRIMARY KEY,
                fingerprint   TEXT NOT NULL,
                kind          TEXT NOT NULL,
                summary       TEXT,
                subjects_json TEXT,
                chain_digest  TEXT,
                status        TEXT NOT NULL,
                rationale     TEXT NOT NULL,
                reviewed_by   TEXT REFERENCES actors(actor_id),
                reviewed_at   TEXT NOT NULL,
                superseded_at TEXT
            )
            """,
            # One live judgement per question. Superseding rather than updating
            # keeps what somebody decided last time readable after the evidence
            # moved -- the same reason nothing else here overwrites.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_question_reviews_live "
            "ON question_reviews (fingerprint) WHERE superseded_at IS NULL",
            "CREATE INDEX IF NOT EXISTS idx_question_reviews_status "
            "ON question_reviews (status)",
        ],
    },
    {
        "version": 10,
        "name": "recompute_keys_per_name_style",
        # `naive_key` now normalises a personal name differently from an
        # organisation's: an honorific leads one, a legal form trails the other.
        # Before this, every name was normalised as an organisation, so
        # "Dr. Mitchell Felder" and "Mitchell Felder" were two keys and two
        # pages for one man -- three, with "Mitchell S. Felder" -- splitting his
        # relations across them.
        #
        # Stored keys are recomputed for the same reason migration 5 did it: a
        # store that keeps matching on the old basis is silently wrong rather
        # than visibly out of date. Pages are recomputed too, which migration 5
        # had no need to do because `entities` did not exist yet.
        "run": lambda store: _recompute_keys_per_style(store),
    },
    {
        "version": 11,
        "name": "resolution_reviews",
        # What somebody decided about two pages, and the evidence they decided
        # it on. Without this a pair examined and rejected is offered again on
        # every pass -- which is how a candidate list teaches people to ignore
        # it, and the reason the evidence gets established from scratch each
        # time by whoever looks next.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS resolution_reviews (
                review_id       TEXT PRIMARY KEY,
                -- The pair, ordered, so which way round somebody looked at
                -- them is not a different question.
                pair            TEXT NOT NULL,
                entity_a        TEXT NOT NULL REFERENCES entities(entity_id),
                entity_b        TEXT NOT NULL REFERENCES entities(entity_id),
                -- A digest of what was known when the judgement was made. A
                -- judgement does not outlive its evidence: a new document
                -- carrying a matching address makes this a different question,
                -- and the pair comes back.
                evidence_digest TEXT NOT NULL,
                status          TEXT NOT NULL,
                rationale       TEXT NOT NULL,
                reviewed_by     TEXT REFERENCES actors(actor_id),
                reviewed_at     TEXT NOT NULL,
                superseded_at   TEXT
            )
            """,
            # One live judgement per pair. Superseding rather than updating
            # keeps what somebody decided last time readable after the evidence
            # moved -- the same reason nothing else here overwrites.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_resolution_reviews_live "
            "ON resolution_reviews (pair) WHERE superseded_at IS NULL",
            "CREATE INDEX IF NOT EXISTS idx_resolution_reviews_status "
            "ON resolution_reviews (status)",
        ],
    },
    {
        "version": 12,
        "name": "registers",
        # A register is reference data, and deliberately not a document.
        #
        # Everything else in this store is a fact read out of a document,
        # carrying a page and an excerpt that `align.py` located. A row in a
        # companies register has neither, and inventing one would be a lie.
        # More to the point, a register import is trivially correct -- so
        # turning its rows into instances would inflate the number extraction
        # quality exists to report with work no model did.
        #
        # So rows live here, never in `instance_index`, `entities` or `edges`,
        # and what they are for is settling a merge: a registered number two
        # pages share is the decisive, rare value this corpus does not
        # otherwise have.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS registers (
                register_id  TEXT PRIMARY KEY,
                name         TEXT NOT NULL,
                description  TEXT,
                -- Where it came from, in a person's words. A register is only
                -- as good as its provenance, and this is not machine-checkable.
                origin       TEXT,
                -- staged until somebody has looked at it. A staged register is
                -- not evidence, which is the whole of the review step.
                status       TEXT NOT NULL DEFAULT 'staged',
                created_at   TEXT NOT NULL,
                created_by   TEXT REFERENCES actors(actor_id),
                promoted_at  TEXT,
                promoted_by  TEXT REFERENCES actors(actor_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS register_rows (
                register_id  TEXT NOT NULL REFERENCES registers(register_id),
                row_no       INTEGER NOT NULL,
                -- Promoted out of the row because matching uses them. `name`
                -- and `naive_key` find a page by what it is called;
                -- `identifier` is the reason a register is worth having.
                name         TEXT,
                naive_key    TEXT,
                identifier   TEXT,
                -- Everything else as it arrived, so nothing is lost on the way
                -- in and a person can see the row they are judging.
                values_json  TEXT NOT NULL,
                status       TEXT NOT NULL DEFAULT 'staged',
                note         TEXT,
                PRIMARY KEY (register_id, row_no)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_register_rows_key "
            "ON register_rows (naive_key)",
            "CREATE INDEX IF NOT EXISTS idx_register_rows_identifier "
            "ON register_rows (identifier)",
        ],
    },
    {
        "version": 13,
        "name": "ontology_candidates",
        # Where an ontology comes from before there is one.
        #
        # Everything else in this store is written against a bundle: a type to
        # file a row under, a property to put a value in. A corpus from a new
        # domain has neither, and the honest first question about it is not
        # "what does this document say" but "what kinds of thing are these
        # documents about". A survey answers that badly on its own and well
        # with somebody reading it, so what it produces is a queue rather than
        # a bundle.
        #
        # Kept apart from `schema_amendments` on purpose. An amendment is a
        # correction to an ontology that is already in force and already has
        # rows filed under it -- accepting one is a patch bump. A candidate is
        # a proposal about a corpus with no ontology at all, so there is
        # nothing to patch and nothing yet filed. Sharing a table would mean
        # one queue where a reviewer cannot tell which question they are being
        # asked.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS ontology_candidates (
                candidate_id TEXT PRIMARY KEY,
                -- Which run proposed it. A survey is re-runnable with a
                -- different engine or a wider sample, and a reviewer needs to
                -- know whether they are looking at one reading or three.
                survey_id    TEXT NOT NULL,
                kind         TEXT NOT NULL,
                -- The proposed type, or for a property the type it belongs to.
                type_id      TEXT NOT NULL,
                property_id  TEXT,
                to_type_id   TEXT,
                data_type    TEXT,
                -- How this type's names normalise, when it is the kind of type
                -- that has names. The engine has no business knowing that a
                -- domain calls its people Person, so this travels in the
                -- bundle -- and a survey that noticed it should say so.
                name_style   TEXT,
                display_name TEXT,
                description  TEXT,
                rationale    TEXT,
                -- Support, and what it is out of. A type seen in one document
                -- of forty is a different proposition from one seen in
                -- thirty-eight, and a reviewer deciding whether to build a
                -- table around it needs both numbers, not a ratio.
                n_documents  INTEGER NOT NULL DEFAULT 0,
                n_sampled    INTEGER NOT NULL DEFAULT 0,
                engine       TEXT,
                source       TEXT,
                status       TEXT NOT NULL DEFAULT 'proposed',
                -- What a person renamed it to. The evidence argued for the
                -- thing, not for the name the machine gave it.
                accepted_as  TEXT,
                created_at   TEXT NOT NULL,
                decided_by   TEXT REFERENCES actors(actor_id),
                decided_at   TEXT,
                note         TEXT
            )
            """,
            # One candidate per shape, however many documents show it -- the
            # same rule `record_schema_amendment` follows, for the same reason:
            # a queue that repeats itself is a queue nobody finishes reading.
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ontology_candidate_shape
            ON ontology_candidates (kind, type_id, IFNULL(property_id, ''),
                                    IFNULL(to_type_id, ''))
            """,
            "CREATE INDEX IF NOT EXISTS idx_ontology_candidates_status "
            "ON ontology_candidates (status)",
            """
            CREATE TABLE IF NOT EXISTS ontology_evidence (
                evidence_id  TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL REFERENCES
                             ontology_candidates(candidate_id),
                document_id  TEXT NOT NULL REFERENCES documents(document_id),
                page_no      INTEGER,
                excerpt      TEXT NOT NULL,
                -- Located by align.py against the document, never taken on
                -- trust. A proposal whose quotation is nowhere in the corpus
                -- is the one kind this table must not carry: it is the whole
                -- of what a reviewer has to go on.
                char_start   INTEGER,
                char_end     INTEGER,
                alignment    TEXT,
                confidence   REAL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_ontology_evidence_candidate "
            "ON ontology_evidence (candidate_id)",
        ],
    },
    {
        "version": 14,
        "name": "redaction",
        # The one thing this store could not do.
        #
        # Everything here is built to be immutable: provenance is the record of
        # what the machine said, a rejected extraction is kept because deleting
        # it would throw away the measurement along with the mistake, and
        # nothing anywhere deletes. That is right for an audit trail and wrong
        # for a corpus of contracts, which carry names, signatures, addresses
        # and third parties who never agreed to be in anybody's database. A
        # deployment that cannot remove a document cannot take one in.
        #
        # So the answer is not a delete. It is a tombstone: the row survives so
        # the count, the ordering and the audit trail stay true, and everything
        # read *from* the document is destroyed. "A document was here, this
        # person removed it, on this date, for this reason" is itself part of
        # the record, and the one fact a deletion would also erase.
        "statements": [
            "ALTER TABLE documents ADD COLUMN redacted_at TEXT",
            "ALTER TABLE documents ADD COLUMN redacted_by TEXT "
            "REFERENCES actors(actor_id)",
            # Why, in the redactor's own words. A redaction nobody can account
            # for later is indistinguishable from data loss.
            "ALTER TABLE documents ADD COLUMN redaction_note TEXT",
            "CREATE INDEX IF NOT EXISTS idx_documents_redacted "
            "ON documents (redacted_at)",
        ],
    },
    {
        "version": 15,
        "name": "entity_register_links",
        # A page, linked to the register row that is about it -- by a person.
        #
        # `registers.matches_for` already finds register rows for a page, on a
        # normalised name, which is the same weak basis the wiki itself is
        # built on. That was enough for its one job: telling a reviewer
        # deciding a merge that two pages land on rows with different
        # identifiers. It is not enough to *keep*, because a wrong name match
        # would then argue confidently for the wrong answer everywhere, for
        # good, instead of once in front of somebody looking at it.
        #
        # So the match stays a proposal and this table holds the decision. What
        # it buys is the thing `registers.py` says the corpus never gets: "only
        # 2 of 74 companies in the calibration corpus state a registered
        # number, and a shared registered number is the decisive, rare value
        # that resolution otherwise never gets". A checked link gives every
        # linked page one.
        #
        # The identifier is deliberately *not* copied onto the page or onto any
        # instance. A register row is not a fact a document states, and writing
        # its number into the corpus would give it a provenance it has not got.
        # The link is the join; the register keeps its own rows.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS entity_register_links (
                entity_id   TEXT NOT NULL REFERENCES entities(entity_id),
                register_id TEXT NOT NULL REFERENCES registers(register_id),
                row_no      INTEGER NOT NULL,
                -- How the pair was put in front of somebody. Kept because a
                -- link proposed on a normalised name and one proposed on a
                -- number the document itself stated are not equally safe, and
                -- a later reader deserves to know which they are looking at.
                basis       TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'proposed',
                note        TEXT,
                decided_by  TEXT REFERENCES actors(actor_id),
                decided_at  TEXT,
                created_at  TEXT NOT NULL,
                PRIMARY KEY (entity_id, register_id, row_no)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_entity_register_entity "
            "ON entity_register_links (entity_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_entity_register_row "
            "ON entity_register_links (register_id, row_no)",
        ],
    },
    {
        "version": 16,
        "name": "history_chain",
        # Make the audit trail prove it was not edited.
        #
        # `edit_history` has always been append-only *by convention*: nothing
        # writes except through core functions, which is true, enforced and
        # tested. But it is a convention, and the file is a SQLite database
        # anybody holding it can open. A row rewritten with `sqlite3` leaves no
        # trace, and the one thing this project most insists on -- that the
        # history is the truth and the current row is a projection of it -- is
        # the one thing it could not demonstrate.
        #
        # So each row now carries the hash of the row before it and a hash of
        # itself. Rewriting any row breaks every link after it, and the break
        # names the row. That turns "nothing should have edited this" into
        # "nothing did".
        #
        # What the chain cannot catch on its own is a wholesale rewrite: an
        # attacker who recomputes the entire chain produces a consistent one.
        # `history_anchors` is the answer, and only because an anchor is meant
        # to be copied *out* of the store -- a head hash you wrote down last
        # Tuesday is evidence the store cannot forge.
        #
        # Existing rows are sealed in place, and the sealing is recorded as its
        # own event rather than done quietly. Hashing a row that was already
        # tampered with would bless the tampering, so what an enrolment attests
        # is the content as it stood at enrolment -- never that the row is what
        # was originally written. `verify_history` says so rather than letting
        # a reader assume otherwise.
        "statements": [
            "ALTER TABLE edit_history ADD COLUMN prev_hash TEXT",
            "ALTER TABLE edit_history ADD COLUMN row_hash TEXT",
            # Redaction nulls `previous_value` and `new_value` on rows already
            # written, by design -- the history keeps what happened and loses
            # what it said. That makes those rows unrecomputable ever after, so
            # they are marked rather than silently failing verification. The
            # chain *linkage* is untouched by a redaction: `row_hash` is not
            # recomputed, so every following row still points where it did.
            "ALTER TABLE edit_history ADD COLUMN payload_redacted_at TEXT",
            """
            CREATE TABLE IF NOT EXISTS history_anchors (
                anchor_id   TEXT PRIMARY KEY,
                seq         INTEGER NOT NULL,
                head_hash   TEXT NOT NULL,
                anchored_at TEXT NOT NULL,
                anchored_by TEXT REFERENCES actors(actor_id),
                note        TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_history_anchors_seq "
            "ON history_anchors (seq)",
        ],
        "run": lambda store: _seal_history(store),
    },
    {
        "version": 17,
        "name": "domains",
        # Who is authoritative for what.
        #
        # Until now anybody who could *see* a page could confirm, reject, merge
        # or rename it, because the only permission in the store was about
        # documents. That is right for one team and wrong for an organisation:
        # Finance's definition of a supplier is not something Marketing should
        # be able to confirm away.
        #
        # A domain is a business area. Types are assigned to one as the default
        # home of their pages, and a single page can be moved. A domain with
        # curators is *stewarded*: only they and administrators decide on its
        # pages. A domain with none behaves as everything did before, so adding
        # this changes nothing for a store that does not use it.
        #
        # Association rows are deleted rather than flagged, and every removal is
        # written to `edit_history` with what was removed, the way a share is.
        # A domain itself is retired, never deleted: its name appears in that
        # history.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS domains (
                domain_id   TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                description TEXT,
                created_by  TEXT REFERENCES actors(actor_id),
                created_at  TEXT NOT NULL,
                retired_at  TEXT
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_domains_name "
            "ON domains (name COLLATE NOCASE) WHERE retired_at IS NULL",
            """
            CREATE TABLE IF NOT EXISTS domain_types (
                type_id     TEXT PRIMARY KEY,
                domain_id   TEXT NOT NULL REFERENCES domains(domain_id),
                assigned_by TEXT REFERENCES actors(actor_id),
                assigned_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS entity_domains (
                entity_id   TEXT PRIMARY KEY REFERENCES entities(entity_id),
                domain_id   TEXT NOT NULL REFERENCES domains(domain_id),
                assigned_by TEXT REFERENCES actors(actor_id),
                assigned_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS domain_curators (
                domain_id  TEXT NOT NULL REFERENCES domains(domain_id),
                actor_id   TEXT NOT NULL REFERENCES actors(actor_id),
                granted_by TEXT REFERENCES actors(actor_id),
                granted_at TEXT NOT NULL,
                PRIMARY KEY (domain_id, actor_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_entity_domains_domain "
            "ON entity_domains (domain_id)",
        ],
    },
    {
        "version": 18,
        "name": "document_sources",
        # Where each copy of a document was found.
        #
        # `documents` is unique on `file_hash`, which is right for the bytes and
        # lossy for everything else. A second copy of a contract used to return
        # "duplicate" and leave no trace, and a directory ingest kept only the
        # basename, so two `agreement.pdf` from different folders were
        # indistinguishable. Content is one thing; *where it was found* is
        # another, and there can be many of them.
        #
        # `original_path` is relative to the ingest root and starts with the
        # root's own folder name ("contracts/Legal/a.pdf"). Never absolute: an
        # absolute path is a username and a directory layout. It is a label,
        # not a location -- nothing opens it.
        #
        # Redaction deletes these rows. A path is often a name.
        #
        # Existing documents get one source each, marked `migrated`, because a
        # document with no "found at" would read as though it had come from
        # nowhere. The folder those files were in was not kept and cannot be
        # recovered, and the row says so.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS ingests (
                ingest_id   TEXT PRIMARY KEY,
                source_kind TEXT NOT NULL,
                source_desc TEXT,
                started_at  TEXT NOT NULL,
                actor_id    TEXT REFERENCES actors(actor_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS document_sources (
                source_id      TEXT PRIMARY KEY,
                document_id    TEXT NOT NULL REFERENCES documents(document_id),
                ingest_id      TEXT NOT NULL REFERENCES ingests(ingest_id),
                original_path  TEXT NOT NULL,
                original_mtime TEXT,
                seen_at        TEXT NOT NULL
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_document_sources_once "
            "ON document_sources (document_id, ingest_id, original_path)",
            "CREATE INDEX IF NOT EXISTS idx_document_sources_path "
            "ON document_sources (original_path)",
        ],
        "run": lambda store: _backfill_sources(store),
    },
    {
        "version": 19,
        "name": "search_misses",
        # Searches that found nothing, counted by what was asked.
        #
        # One row per distinct query, so a question asked forty times is one
        # line with `n = 40` rather than forty. The text a person typed is kept
        # because it is the only thing that says what they were looking for, and
        # that makes it sensitive: administrators read it, nobody else does, and
        # no actor is recorded against it. It is telemetry rather than a fact,
        # so it is not in `edit_history`.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS search_misses (
                query_key  TEXT PRIMARY KEY,
                query      TEXT NOT NULL,
                n          INTEGER NOT NULL DEFAULT 1,
                first_seen TEXT NOT NULL,
                last_seen  TEXT NOT NULL
            )
            """,
        ],
    },
    {
        "version": 20,
        "name": "knowledge_gaps",
        # A question the wiki could not answer, that someone decided is worth
        # answering.
        #
        # `search_misses` is telemetry; this is a task. One gap per query, so a
        # question that keeps being asked is one line, and its count is read
        # from the misses rather than copied here. Nothing is deleted: a gap is
        # answered or dismissed, with who and why, and can be reopened.
        #
        # `domain_id` is NULL until someone routes it, and an unrouted gap is
        # seen by administrators only. The query is what a person typed, so it
        # is never copied into `edit_history`.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS knowledge_gaps (
                gap_id          TEXT PRIMARY KEY,
                query_key       TEXT NOT NULL UNIQUE,
                query           TEXT NOT NULL,
                domain_id       TEXT REFERENCES domains(domain_id),
                status          TEXT NOT NULL DEFAULT 'open'
                                CHECK (status IN ('open', 'answered', 'dismissed')),
                created_by      TEXT REFERENCES actors(actor_id),
                created_at      TEXT NOT NULL,
                resolved_by     TEXT REFERENCES actors(actor_id),
                resolved_at     TEXT,
                resolution_note TEXT,
                entity_id       TEXT REFERENCES entities(entity_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_knowledge_gaps_domain "
            "ON knowledge_gaps (domain_id, status)",
        ],
    },
    {
        "version": 21,
        "name": "page_feedback",
        # Somebody -- usually an agent -- says a page is wrong, out of date,
        # missing something or unclear. It goes to the people who decide on that
        # page; it changes nothing on the page itself.
        #
        # Deleted with its page by redaction (the comment is about a page that no
        # longer exists), and otherwise never deleted: settled feedback stays,
        # with who and why. The comment is kept out of `edit_history`.
        "statements": [
            """
            CREATE TABLE IF NOT EXISTS page_feedback (
                feedback_id     TEXT PRIMARY KEY,
                entity_id       TEXT NOT NULL REFERENCES entities(entity_id),
                kind            TEXT NOT NULL
                                CHECK (kind IN ('wrong', 'outdated', 'missing', 'unclear')),
                comment         TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'open'
                                CHECK (status IN ('open', 'addressed', 'dismissed')),
                created_by      TEXT REFERENCES actors(actor_id),
                created_at      TEXT NOT NULL,
                resolved_by     TEXT REFERENCES actors(actor_id),
                resolved_at     TEXT,
                resolution_note TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_page_feedback_entity "
            "ON page_feedback (entity_id, status)",
        ],
    },
    {
        "version": 22,
        "name": "page_layout",
        # Where each line of an OCR'd page was on the scan, as JSON keyed by
        # offsets into `text`, so a quoted fact can be drawn on the image.
        # Null for a page read from a text layer, which has no geometry.
        # Removed with the page by redaction (the row itself is deleted).
        "statements": [
            "ALTER TABLE document_pages ADD COLUMN layout_json TEXT",
        ],
    },
    {
        "version": 23,
        "name": "source_moved",
        # A person filed the document somewhere else. The path it was found at
        # stays as history; it just stops counting toward folders.
        "statements": [
            "ALTER TABLE document_sources ADD COLUMN moved_at TEXT",
        ],
    },
    {
        "version": 24,
        "name": "link_cardinality",
        # `one`: each thing on the "from" side has a single one on the "to" side
        # (an email's sender). `many`, or empty for older rows: it can have several.
        "statements": [
            "ALTER TABLE ontology_candidates ADD COLUMN cardinality TEXT",
        ],
    },
]


def _recompute_keys_per_style(store) -> int:
    """Recompute every stored key in the style its type asks for.

    Covers both places a key is stored: the instance tables and `entities`.
    A page written under the old style and looked up under the new one silently
    never matches, which reads as "no page exists" rather than as a bug.

    A store with no active bundle has nothing to ask, and this is correctly a
    no-op -- the default style is what those keys were already computed with.
    """
    from . import bundle as bundle_mod
    from .utils import naive_key, new_id, now, to_json

    bundle = bundle_mod.active(store)
    if bundle is None:
        return 0

    styles = {o["id"]: bundle_mod.name_style(o)
              for o in bundle_mod.object_types(bundle)}
    if not any(styles.values()):
        return 0

    changed = 0
    for type_id, style in styles.items():
        if not style:
            continue
        obj = bundle_mod.object_type(bundle, type_id)
        table = bundle_mod.table_name(obj) if obj else None
        if not table or not store.table_exists(table):
            continue
        columns = {row[1] for row in store.execute(f'PRAGMA table_info("{table}")')}
        if not {"naive_key", "name"} <= columns:
            continue
        for row in store.query(
                f'SELECT instance_id, name, naive_key FROM "{table}" '
                "WHERE name IS NOT NULL AND name != ''"):
            fresh = naive_key(row["name"], style)
            if fresh == row["naive_key"]:
                continue
            store.execute(f'UPDATE "{table}" SET naive_key = ? WHERE instance_id = ?',
                          (fresh, row["instance_id"]))
            changed += 1

    for row in store.query(
            "SELECT entity_id, type_id, canonical_name, naive_key FROM entities "
            "WHERE canonical_name IS NOT NULL AND canonical_name != ''"):
        fresh = naive_key(row["canonical_name"], styles.get(row["type_id"]))
        if fresh == row["naive_key"]:
            continue
        store.execute("UPDATE entities SET naive_key = ? WHERE entity_id = ?",
                      (fresh, row["entity_id"]))
        changed += 1

    if changed:
        # Anything matched on the old keys is now out of date. Silently stale is
        # worse than visibly stale, which is why the staleness machinery exists.
        store.execute(
            "UPDATE concept_evaluations SET stale = 1, stale_reason = ? "
            "WHERE kind = 'corpus' AND COALESCE(stale, 0) = 0",
            ("Name matching keys were recomputed per name style; corpus matches "
             "need re-running.",))
        store.execute(
            "INSERT INTO edit_history (id, table_name, row_id, document_id, action, "
            "previous_value, new_value, edited_by, edited_at, note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new_id("edit"), "instances_*,entities", "naive_key", None, "migrate",
             None, to_json({"rows_changed": changed, "migration": 10}), None, now(),
             "Keys are now computed in the style the bundle gives each type, so a "
             "personal name no longer keeps the honorific that split it from "
             "itself."))
    return changed


def _recompute_naive_keys(store) -> int:
    """Rewrite every stored `naive_key` with the current function.

    Which tables carry the column is a bundle question, so it is read from the
    schema rather than assumed. On a store with no bundle applied yet there are
    none, and this is correctly a no-op.
    """
    from .utils import naive_key, new_id, now, to_json

    tables = [row[0] for row in store.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name LIKE 'instances_%'")]

    changed = 0
    for table in tables:
        columns = {row[1] for row in store.execute(f'PRAGMA table_info("{table}")')}
        if not {"naive_key", "name"} <= columns:
            continue
        for row in store.query(
                f'SELECT instance_id, name, naive_key FROM "{table}" '
                "WHERE name IS NOT NULL AND name != ''"):
            fresh = naive_key(row["name"])
            if fresh == row["naive_key"]:
                continue
            store.execute(f'UPDATE "{table}" SET naive_key = ? WHERE instance_id = ?',
                          (fresh, row["instance_id"]))
            changed += 1

    if changed:
        # Corpus matching ran on the old keys, so any comparison built on it is
        # now out of date. Silently stale is worse than visibly stale, which is
        # the whole reason the staleness machinery exists.
        store.execute(
            "UPDATE concept_evaluations SET stale = 1, stale_reason = ? "
            "WHERE kind = 'corpus' AND COALESCE(stale, 0) = 0",
            ("Name matching keys were recomputed; corpus matches need re-running.",))
        store.execute(
            "INSERT INTO edit_history (id, table_name, row_id, document_id, action, "
            "previous_value, new_value, edited_by, edited_at, note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new_id("edit"), "instances_*", "naive_key", None, "migrate", None,
             to_json({"rows_changed": changed, "migration": 5}), None, now(),
             "Legal-form suffixes are now stripped only where they trail, so a "
             "holding company no longer shares a key with its subsidiary."))
    return changed


def _seal_history(store) -> int:
    """Enrol the rows that predate the chain, and say that is what happened.

    Walks `edit_history` in `seq` order and writes each row's link. The
    enrolment is appended to the history as its own event, which matters more
    than it looks: what a sealed row attests is its content **as it stood at
    enrolment**. Hashing a row that had already been tampered with would bless
    the tampering, and a reader who was not told that would reasonably assume
    the chain reached back to when the row was written. It does not, and the
    event says so.
    """
    from .audit import chain_digest
    from .utils import new_id, now, to_json

    rows = store.query("SELECT * FROM edit_history ORDER BY seq")
    if not rows:
        # A store created at version 16 has nothing to enrol, and no caveat to
        # record: its chain starts at its first real event and reaches back to
        # the beginning. Writing "0 rows were sealed" here would be a bookkeeping
        # entry claiming something happened, as the first line of every new
        # store's history.
        return 0

    prev_hash = None
    for row in rows:
        row_hash = chain_digest(prev_hash, row)
        store.execute(
            "UPDATE edit_history SET prev_hash = ?, row_hash = ? WHERE seq = ?",
            (prev_hash, row_hash, row["seq"]))
        prev_hash = row_hash

    # Appended after the sealing, so it is the first row whose hash attests the
    # moment it was written rather than the moment it was enrolled.
    store.execute(
        "INSERT INTO edit_history (id, table_name, row_id, document_id, action, "
        "previous_value, new_value, edited_by, edited_at, note, prev_hash, "
        "row_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (new_id("edit"), "edit_history", "chain", None, "migrate", None,
         to_json({"rows_sealed": len(rows), "migration": 16}), None, now(),
         f"{len(rows)} existing row(s) were enrolled in the hash chain. Their "
         "hashes attest their content as it stood at this moment, not as it "
         "was written -- nothing before this point can be proved unedited. "
         "Every row after it can.", prev_hash, None))
    sealed = store.one(
        "SELECT * FROM edit_history ORDER BY seq DESC LIMIT 1")
    store.execute("UPDATE edit_history SET row_hash = ? WHERE seq = ?",
                  (chain_digest(prev_hash, sealed), sealed["seq"]))
    return len(rows)


def _backfill_sources(store) -> int:
    """One `migrated` source per existing document, from its filename."""
    from .utils import new_id, now

    rows = store.query(
        "SELECT document_id, filename, date_added FROM documents "
        "WHERE redacted_at IS NULL")
    if not rows:
        return 0
    ingest_id = new_id("ing")
    store.execute(
        "INSERT INTO ingests (ingest_id, source_kind, source_desc, started_at) "
        "VALUES (?,?,?,?)",
        (ingest_id, "migrated",
         "Recorded from the filename when this store was upgraded. The folder "
         "each file was in was not kept and cannot be recovered.", now()))
    for row in rows:
        store.execute(
            "INSERT INTO document_sources (source_id, document_id, ingest_id, "
            "original_path, seen_at) VALUES (?,?,?,?,?)",
            (new_id("src"), row["document_id"], ingest_id, row["filename"],
             row["date_added"]))
    return len(rows)
