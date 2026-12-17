"use strict";

(() => {
    const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled"]);
    let consoleInstance = null;
    let drawerEl = null;

    const TASK_ACTION_LABELS = {
        startup_auto_sync: "Startup Auto-Sync",
        sync: "Sync",
        sync_game: "Sync",
        install: "Install",
        install_game: "Install",
        update: "Update",
        update_game: "Update",
        verify: "Verify",
        verify_game: "Verify",
        move: "Move",
        move_game: "Move",
        remove: "Remove",
        remove_game: "Remove",
        auth: "Authenticate",
        import: "Import",
        ignore: "Ignore",
        clear_ignores: "Clear Ignores",
        link: "Link IDs",
        download_meta: "Download Meta",
        download_metadata: "Download Metadata",
        download_media: "Download Media",
        import_meta: "Import Meta",
        import_metadata: "Import Metadata",
        import_media: "Import Media",
    };

    const TASK_SOURCE_LABELS = {
        all: "All Sources",
        steam: "Steam",
        epic: "Epic Games",
        gog: "GOG.com",
        gog_games: "GOG-games.to",
        amazon: "Amazon Games",
        grabbed: "Grabbed",
        local: "Local",
        xbox: "Xbox",
        depot: "Depot",
    };

    const TASK_QUALIFIER_LABELS = {
        missing: "Missing",
        all: "All",
        updated: "Updated",
        duplicates_only: "Duplicates Only",
        single: "Single",
    };

    const TASK_MODULE_PREFIXES = [
        ["ignores_", "Ignores Generator"],
        ["launchbox_", "LaunchBox Updater"],
        ["playnite_", "Playnite Updater"],
        ["nonsteam_", "Non-Steam Updater"],
        ["backuphandler_", "Backup Handler"],
    ];

    const humanizeSlug = (raw) =>
        String(raw || "")
            .replace(/-/g, "_")
            .split("_")
            .filter(Boolean)
            .map((p) => p.charAt(0).toUpperCase() + p.slice(1))
            .join(" ");

    const formatJobTitle = (job) => {
        if (job?.title) return String(job.title);
        const cmd = String(job?.command || "").trim() || String(job?.operation || "").trim() || "Task";
        if (TASK_ACTION_LABELS[cmd]) return TASK_ACTION_LABELS[cmd];

        const dotted = {
            "startup.auto_sync": "Startup Auto-Sync",
            "operations.sync": "Sync · All Sources",
            "operations.update": "Update · All Sources",
            "operations.verify": "Verify · All Sources",
            "operations.ignores.add": "Ignore",
            "operations.ignores.clear": "Clear Ignores · All Sources",
            "meta.links": "Link IDs · All Sources",
        };
        if (dotted[cmd]) return dotted[cmd];

        if (cmd.startsWith("schedule:")) {
            const taskLabel = humanizeSlug(cmd.slice("schedule:".length) || "task") || "Task";
            return `Scheduled · ${taskLabel}`;
        }

        if (cmd.startsWith("module:") || cmd.startsWith("global_action:")) {
            const parts = cmd.split(":").slice(1);
            let slug = (parts[0] || "").replace(/^opt_/, "");
            let src = parts[1] || "";
            if (!src) {
                for (const key of Object.keys(TASK_SOURCE_LABELS)) {
                    if (key !== "all" && slug.endsWith(`_${key}`)) {
                        src = key;
                        slug = slug.slice(0, -(key.length + 1));
                        break;
                    }
                }
            }
            let modLabel = "Module";
            let actionSlug = slug;
            for (const [prefix, label] of TASK_MODULE_PREFIXES) {
                if (slug.startsWith(prefix)) {
                    modLabel = label;
                    actionSlug = slug.slice(prefix.length);
                    break;
                }
            }
            const titleParts = [modLabel, humanizeSlug(actionSlug || slug)];
            if (src) titleParts.push(TASK_SOURCE_LABELS[src] || humanizeSlug(src));
            if (parts[2]) titleParts.push(parts[2]);
            return titleParts.join(" · ");
        }

        if (cmd.startsWith("meta.download:") || cmd.startsWith("meta.import:")) {
            const [head, scope = "meta", selection] = cmd.split(":");
            const mode = head.split(".")[1];
            const action = TASK_ACTION_LABELS[`${mode}_${scope}`] || `${humanizeSlug(mode)} ${humanizeSlug(scope)}`;
            const qual = selection ? (TASK_QUALIFIER_LABELS[selection] || humanizeSlug(selection)) : "";
            return qual ? `${action} · All Sources (${qual})` : `${action} · All Sources`;
        }

        if (cmd.includes(":")) {
            const [head, ...rest] = cmd.split(":");
            if (dotted[head]) {
                const qual = rest[0] ? (TASK_QUALIFIER_LABELS[rest[0]] || humanizeSlug(rest[0])) : "";
                return qual ? `${dotted[head]} (${qual})` : dotted[head];
            }
            const action = TASK_ACTION_LABELS[head] || humanizeSlug(head);
            if (!rest.length) return action;
            let scopeLabel;
            let extra;
            if (rest[0] === "selected" && rest.length >= 2) {
                scopeLabel = `${rest[1]} Selected`;
                extra = rest.slice(2);
            } else {
                scopeLabel = TASK_SOURCE_LABELS[rest[0]] || humanizeSlug(rest[0]);
                extra = rest.slice(1);
            }
            if (!extra.length) return `${action} · ${scopeLabel}`;
            if (extra.length === 1 && TASK_QUALIFIER_LABELS[extra[0]]) {
                return `${action} · ${scopeLabel} (${TASK_QUALIFIER_LABELS[extra[0]]})`;
            }
            return [action, scopeLabel, ...extra].join(" · ");
        }

        return humanizeSlug(cmd.replace(/\./g, "_")) || cmd;
    };

    const getStartupSyncEl = () => document.getElementById("startup-sync-state");
    const getPendingStartupJobId = () => getStartupSyncEl()?.dataset?.startupSyncJob || "";
    const clearPendingStartupJobId = () => {
        const el = getStartupSyncEl();
        if (el) el.dataset.startupSyncJob = "";
    };

    const refreshGrid = () => {
        if (typeof htmx !== "undefined") {
            htmx.trigger("#filter-form", "submit");
        }
    };

    const applyOpenDrawerClasses = () => {
        drawerEl = drawerEl || document.getElementById("terminal-drawer");
        if (!drawerEl) return;
        drawerEl.classList.remove("translate-y-full", "pointer-events-none");
    };

    const applyCloseDrawerClasses = () => {
        drawerEl = drawerEl || document.getElementById("terminal-drawer");
        if (!drawerEl) return;
        drawerEl.classList.add("translate-y-full", "pointer-events-none");
    };

    const checkPendingStartupSync = async (jobs) => {
        const pendingJobId = getPendingStartupJobId();
        if (!pendingJobId) return;

        let job = Array.isArray(jobs) ? jobs.find((j) => j.id === pendingJobId) : null;
        if (!job) {
            try {
                const res = await fetch(`/api/v1/jobs/${encodeURIComponent(pendingJobId)}`);
                if (res.ok) job = await res.json();
            } catch (_) { }
        }
        if (job && TERMINAL_STATUSES.has(job.status)) {
            clearPendingStartupJobId();
            refreshGrid();
        }
    };

    const openDrawer = () => {
        if (consoleInstance) {
            consoleInstance.openDrawer();
        } else {
            applyOpenDrawerClasses();
        }
    };

    const closeDrawer = () => {
        if (consoleInstance) {
            consoleInstance.closeDrawer();
        } else {
            applyCloseDrawerClasses();
        }
    };

    const toggleDrawer = () => {
        drawerEl = drawerEl || document.getElementById("terminal-drawer");
        if (!drawerEl) return;
        if (drawerEl.classList.contains("translate-y-full")) {
            openDrawer();
        } else {
            closeDrawer();
        }
    };

    const cancelActiveJob = () => {
        const activeId = consoleInstance?.getActiveJobId();
        if (activeId) {
            consoleInstance.cancelJob(activeId);
        }
    };

    const bindCustomEvents = () => {
        document.body.addEventListener("htmx:responseError", ({ detail }) => {
            const status = detail?.xhr?.status;
            if (!status || status < 400) return;
            let msg;
            try {
                const parsed = JSON.parse(detail.xhr.responseText);
                msg = parsed?.error?.message || (typeof parsed?.detail === "string" ? parsed.detail : undefined);
            } catch { }
            if (!msg) {
                if (status === 409) msg = "Another job is already running";
                else if (status === 500) msg = "Server error — please try again";
                else msg = `Server error (${status})`;
            }
            if (typeof window.showToast === "function") {
                window.showToast(msg, "error");
            }
        });
    };

    const handleJobApiResponse = (data) => {
        if (!data || !data.id || !consoleInstance) return;
        const jobMeta = {
            command: data.command,
            title: data.title,
            operation: data.operation,
            category: data.category,
            status: data.status,
            created_at: data.created_at,
        };
        if (data.deduplicated) {
            consoleInstance.registerStartedJob(data.id, jobMeta, { openDrawer: true });
            if (typeof window.showToast === "function") {
                window.showToast("Already queued or running", "info");
            }
            return;
        }
        if (data.status === "pending") {
            consoleInstance.registerStartedJob(data.id, jobMeta, { openDrawer: true });
            if (typeof window.showToast === "function") {
                window.showToast("Added to queue", "info");
            }
            return;
        }
        consoleInstance.registerStartedJob(data.id, jobMeta, { openDrawer: true });
    };

    const init = () => {
        drawerEl = document.getElementById("terminal-drawer");
        const rootEl = document.getElementById("job-console-root");
        const navStatusEl = document.getElementById("terminal-nav-status");
        if (!rootEl || typeof window.createJobConsole !== "function") return;

        consoleInstance = window.createJobConsole({
            rootEl,
            drawerEl,
            navStatusEl,
            apiPrefix: "/api/v1",
            supportsInput: true,
            autoOpenOnPrompt: true,
            formatJobTitle,
            onJobTerminal: (job) => {
                if (getPendingStartupJobId() === job.id) {
                    clearPendingStartupJobId();
                }
                refreshGrid();
            },
            onJobsSynced: (jobs) => {
                checkPendingStartupSync(jobs);
            },
            onRequestOpen: applyOpenDrawerClasses,
            onRequestClose: applyCloseDrawerClasses,
            notify: (msg, type) => {
                if (typeof window.showToast === "function") {
                    window.showToast(msg, type);
                }
            },
        });

        const startupJobId = getPendingStartupJobId();
        consoleInstance.init();
        if (startupJobId) {
            consoleInstance.registerStartedJob(
                startupJobId,
                { command: "startup_auto_sync", title: "Startup Auto-Sync", operation: "startup.auto_sync" },
                { openDrawer: false }
            );
        }
        bindCustomEvents();
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }

    window.toggleTerminalDrawer = toggleDrawer;
    window.openTerminalDrawer = openDrawer;
    window.closeTerminalDrawer = closeDrawer;
    window.cancelActiveJob = cancelActiveJob;
    window.handleJobApiResponse = handleJobApiResponse;
})();
