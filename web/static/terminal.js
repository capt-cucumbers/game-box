"use strict";

(() => {
    const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled"]);
    let consoleInstance = null;
    let drawerEl = null;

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
                if (status === 409) msg = "A job is already running — please wait for it to finish.";
                else if (status === 500) msg = "Internal server error. Please try again.";
                else msg = `Server error (${status}).`;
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
                window.showToast("Equivalent job already queued or active", "info");
            }
            return;
        }
        if (data.status === "pending") {
            consoleInstance.registerStartedJob(data.id, jobMeta, { openDrawer: true });
            if (typeof window.showToast === "function") {
                window.showToast("Job queued behind active task", "info");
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
