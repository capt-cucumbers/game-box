"use strict";

// ── Utilities ─────────────────────────────────────────────────────────────

const showToast = (message, type = "info") => {
    const text = typeof message === "string" ? message.trim() : String(message ?? "");
    if (!text) return () => {};
    let container = document.getElementById("toast-container");
    if (!container) {
        container = document.createElement("div");
        container.id = "toast-container";
        container.style.cssText = [
            "position:fixed", "bottom:1.5rem", "right:1.5rem", "z-index:9999",
            "display:flex", "flex-direction:column", "align-items:flex-end", "gap:0.5rem",
            "pointer-events:none",
        ].join(";");
        document.body.appendChild(container);
    }
    const colors = { info: "#334155", success: "#14532d", error: "#7f1d1d", warning: "#78350f" };
    const toast = document.createElement("div");
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");
    toast.style.cssText = [
        `background:${colors[type] ?? colors.info}`, "color:#e2e8f0",
        "padding:0.65rem 1.1rem", "border-radius:0.5rem", "font-size:0.8rem",
        "box-shadow:0 4px 12px rgba(0,0,0,0.4)", "max-width:320px",
        "pointer-events:auto", "transition:opacity 0.3s ease",
    ].join(";");
    toast.textContent = text;
    container.appendChild(toast);
    let dismissed = false;
    const remove = () => {
        if (dismissed) return;
        dismissed = true;
        clearTimeout(timer);
        toast.style.opacity = "0";
        setTimeout(() => toast.remove(), 300);
    };
    const timer = setTimeout(remove, 3500);
    return remove;
};

window.showToast = showToast;


// ── Component Initialization ──────────────────────────────────────────────

document.addEventListener("alpine:init", () => {

    // ── App Store ──
    Alpine.store("app", {
        isLight: (localStorage.getItem("app_is_light") ?? "false") === "true",

        init() {
            Alpine.effect(() => {
                const theme = this.isLight ? "light" : "dark";
                document.documentElement.setAttribute("data-theme", theme);
                localStorage.setItem("app_is_light", this.isLight.toString());
            });
        }
    });

    // ── Game Selection
    Alpine.store("selection", {
        selected: [],
        updateTimer: null,

        toggle(gameId, sourceId, element) {
            const index = this.selected.findIndex(g => g.game_id === gameId && g.source_id === sourceId);
            if (index > -1) {
                this.selected.splice(index, 1);
                element.classList.remove("game-selected");
            } else {
                this.selected.push({ game_id: gameId, source_id: sourceId });
                element.classList.add("game-selected");
            }
            this.updateDropdown();
        },

        clear() {
            const hadSelection = this.selected.length > 0;
            this.selected = [];
            document.querySelectorAll(".game-select-item").forEach(item => item.classList.remove("game-selected"));
            if (hadSelection) {
                this.updateDropdown();
            }
        },

        updateDropdown() {
            clearTimeout(this.updateTimer);
            this.updateTimer = setTimeout(() => {
                const sourceId = new URLSearchParams(window.location.search).get("source_id") || "";
                const targets = this.selected.map(g => `${g.source_id}:${g.game_id}`).join(",");
                if (typeof htmx !== "undefined") {
                    htmx.ajax("GET", `/ui/operations/dropdown?targets=${encodeURIComponent(targets)}&source_id=${encodeURIComponent(sourceId)}`, {
                        target: "#operations-panel-container",
                        swap: "outerHTML",
                    });
                }
            }, 150);
        }
    });
});


// ── Global Event Observers ────────────────────────────────────────────────

document.addEventListener("DOMContentLoaded", () => {
    // ── Nested Flyout Submenu Controller (Hover Intent + Safe Corridor + Click Pin) ──

    const SUBMENU_CLOSE_DELAY_MS = 450;
    const SUBMENU_SWITCH_DELAY_MS = 75;
    const SUBMENU_TRIANGLE_DEFER_MS = 300;
    const SUBMENU_EDGE_PADDING_PX = 14;
    const SUBMENU_MIN_VIEWPORT_MARGIN_PX = 8;

    let closeSubmenuTimer = null;
    let switchSubmenuTimer = null;
    let pendingSwitchLi = null;
    let triggerTrail = [];
    let lastCheckedProgressX = null;

    const clearSubmenuTimers = () => {
        if (closeSubmenuTimer) {
            clearTimeout(closeSubmenuTimer);
            closeSubmenuTimer = null;
        }
        if (switchSubmenuTimer) {
            clearTimeout(switchSubmenuTimer);
            switchSubmenuTimer = null;
        }
        pendingSwitchLi = null;
        lastCheckedProgressX = null;
    };

    const pointSign = (p1x, p1y, p2x, p2y, p3x, p3y) =>
        (p1x - p3x) * (p2y - p3y) - (p2x - p3x) * (p1y - p3y);

    const pointInTriangle = (px, py, ax, ay, bx, by, cx, cy) => {
        const d1 = pointSign(px, py, ax, ay, bx, by);
        const d2 = pointSign(px, py, bx, by, cx, cy);
        const d3 = pointSign(px, py, cx, cy, ax, ay);
        const hasNeg = d1 < 0 || d2 < 0 || d3 < 0;
        const hasPos = d1 > 0 || d2 > 0 || d3 > 0;
        return !(hasNeg && hasPos);
    };

    const getSubmenuLi = (el) => {
        const li = el?.closest?.("li.group");
        if (!li || !li.closest(".dropdown-content")) return null;
        return li.querySelector(":scope > .dropdown-submenu") ? li : null;
    };

    const getActiveSubmenuLi = () => {
        const openLi = document.querySelector("details.dropdown[open] .dropdown-content li.open");
        return openLi && openLi.isConnected ? openLi : null;
    };

    const positionDropdownAlignment = (details) => {
        if (!details || !details.open) return;
        if (!details.querySelector(".dropdown-submenu")) return;
        const menu = details.querySelector(".dropdown-content");
        const menuRect = menu ? menu.getBoundingClientRect() : details.getBoundingClientRect();
        const estimatedSubWidth = 280;
        const spaceRight = window.innerWidth - menuRect.right - SUBMENU_MIN_VIEWPORT_MARGIN_PX;
        const spaceLeft = menuRect.left - SUBMENU_MIN_VIEWPORT_MARGIN_PX;
        const openLeft = spaceRight < estimatedSubWidth && spaceLeft >= spaceRight;
        details.classList.toggle("submenu-left", openLeft);
        details.classList.toggle("submenu-right", !openLeft);
    };

    const clampSubmenuToViewport = (details, li) => {
        const submenu = li.querySelector(":scope > .dropdown-submenu");
        if (!submenu) return;
        submenu.style.top = "";
        submenu.style.bottom = "";

        const pad = SUBMENU_MIN_VIEWPORT_MARGIN_PX;
        const subRect = submenu.getBoundingClientRect();
        if (subRect.width > 0) {
            const overflowsRight = subRect.right > window.innerWidth - pad;
            const overflowsLeft = subRect.left < pad;
            const menu = details.querySelector(".dropdown-content");
            const menuRect = menu ? menu.getBoundingClientRect() : details.getBoundingClientRect();
            const spaceRight = window.innerWidth - menuRect.right - pad;
            const spaceLeft = menuRect.left - pad;
            if (overflowsRight && !details.classList.contains("submenu-left") && spaceLeft > spaceRight) {
                details.classList.add("submenu-left");
                details.classList.remove("submenu-right");
            } else if (overflowsLeft && details.classList.contains("submenu-left") && spaceRight > spaceLeft) {
                details.classList.remove("submenu-left");
                details.classList.add("submenu-right");
            }
        }

        const alignedRect = submenu.getBoundingClientRect();
        const liRect = li.getBoundingClientRect();
        if (details.classList.contains("dropdown-top")) {
            if (alignedRect.top < pad) {
                const needed = pad - alignedRect.top;
                const roomBelow = Math.max(0, window.innerHeight - pad - alignedRect.bottom);
                const maxOverlap = Math.max(0, liRect.top - alignedRect.top);
                const shiftDown = Math.min(needed, roomBelow, maxOverlap);
                if (shiftDown > 0) submenu.style.bottom = `${-shiftDown}px`;
            }
        } else if (alignedRect.bottom > window.innerHeight - pad) {
            const needed = alignedRect.bottom - (window.innerHeight - pad);
            const roomAbove = Math.max(0, alignedRect.top - pad);
            const maxOverlap = Math.max(0, alignedRect.bottom - liRect.bottom);
            const shiftUp = Math.min(needed, roomAbove, maxOverlap);
            if (shiftUp > 0) submenu.style.top = `${-shiftUp}px`;
        }
    };

    const closeSubmenuLi = (li) => {
        if (!li) return;
        li.classList.remove("open");
        delete li.dataset.submenuPinned;
        const submenu = li.querySelector(":scope > .dropdown-submenu");
        if (submenu) {
            submenu.style.top = "";
            submenu.style.bottom = "";
        }
        triggerTrail = [];
    };

    const closeAllSubmenus = (scope = document) => {
        scope.querySelectorAll("details.dropdown li.open").forEach(closeSubmenuLi);
        clearSubmenuTimers();
    };

    const openSubmenuLi = (li, { pin = false } = {}) => {
        if (!li) return;
        const details = li.closest("details.dropdown");
        if (!details || !details.open) return;
        clearSubmenuTimers();
        li.parentElement?.querySelectorAll(":scope > li.open").forEach((other) => {
            if (other !== li) closeSubmenuLi(other);
        });
        positionDropdownAlignment(details);
        li.classList.add("open");
        if (pin) {
            li.dataset.submenuPinned = "true";
        } else {
            delete li.dataset.submenuPinned;
        }
        clampSubmenuToViewport(details, li);
    };

    const recordTriggerPoint = (li, x, y) => {
        const now = performance.now();
        if (triggerTrail.length && triggerTrail[0].li !== li) {
            triggerTrail = [];
        }
        triggerTrail.push({ li, x, y, t: now });
        while (triggerTrail.length > 5) {
            triggerTrail.shift();
        }
    };

    const getAnchorForSubmenu = (activeLi, x, y) => {
        if (!triggerTrail.length || triggerTrail[0].li !== activeLi) return null;
        const now = performance.now();
        for (let i = 0; i < triggerTrail.length; i += 1) {
            if (now - triggerTrail[i].t >= 45 || i === 0) {
                return triggerTrail[i];
            }
        }
        return { x, y };
    };

    const getSubmenuCorridorInfo = (activeLi, px, py) => {
        const submenu = activeLi.querySelector(":scope > .dropdown-submenu");
        if (!submenu) return { inside: false, edgeX: null, opensLeft: false };
        const subRect = submenu.getBoundingClientRect();
        if (subRect.width === 0 || subRect.height === 0) {
            return { inside: false, edgeX: null, opensLeft: false };
        }
        const anchor = getAnchorForSubmenu(activeLi, px, py);
        if (!anchor) return { inside: false, edgeX: null, opensLeft: false };

        const liRect = activeLi.getBoundingClientRect();
        const opensLeft = subRect.right <= liRect.left + 8;
        const edgeX = opensLeft ? subRect.right : subRect.left;

        const validSide = opensLeft ? anchor.x >= edgeX && px <= anchor.x + 2 : anchor.x <= edgeX && px >= anchor.x - 2;
        if (!validSide) return { inside: false, edgeX, opensLeft };

        const inside = pointInTriangle(
            px,
            py,
            anchor.x,
            anchor.y,
            edgeX,
            subRect.top - SUBMENU_EDGE_PADDING_PX,
            edgeX,
            subRect.bottom + SUBMENU_EDGE_PADDING_PX,
        );
        return { inside, edgeX, opensLeft };
    };

    const hasMovedCloserToEdge = (px, edgeX, opensLeft) => {
        if (edgeX === null) return false;
        if (lastCheckedProgressX === null) {
            lastCheckedProgressX = px;
            return false;
        }
        const delta = opensLeft ? lastCheckedProgressX - px : px - lastCheckedProgressX;
        if (delta >= 3) {
            lastCheckedProgressX = px;
            return true;
        }
        return false;
    };

    const scheduleCloseSubmenu = (li, delayMs, { refresh = false } = {}) => {
        if (!li || li.dataset.submenuPinned === "true") return;
        if (closeSubmenuTimer && !refresh) return;
        if (closeSubmenuTimer) clearTimeout(closeSubmenuTimer);
        closeSubmenuTimer = setTimeout(() => {
            closeSubmenuTimer = null;
            if (li.isConnected && li.classList.contains("open") && li.dataset.submenuPinned !== "true") {
                closeSubmenuLi(li);
            }
        }, delayMs);
    };

    const scheduleSwitchSubmenu = (activeLi, targetLi, delayMs, { refresh = false } = {}) => {
        if (switchSubmenuTimer && pendingSwitchLi === targetLi && !refresh) return;
        if (switchSubmenuTimer) clearTimeout(switchSubmenuTimer);
        pendingSwitchLi = targetLi;
        switchSubmenuTimer = setTimeout(() => {
            switchSubmenuTimer = null;
            pendingSwitchLi = null;
            if (targetLi.isConnected && targetLi.closest("details.dropdown[open]")) {
                openSubmenuLi(targetLi, { pin: false });
            } else if (activeLi?.isConnected) {
                closeSubmenuLi(activeLi);
            }
        }, delayMs);
    };

    const handleSubmenuPointer = (evt) => {
        if (evt.pointerType === "touch") return;
        const activeLi = getActiveSubmenuLi();
        const targetLi = getSubmenuLi(evt.target);

        if (!activeLi) {
            if (
                targetLi
                && targetLi.closest("details.dropdown[open]")
                && !targetLi.querySelector(":scope > .dropdown-submenu")?.contains(evt.target)
            ) {
                openSubmenuLi(targetLi, { pin: false });
                recordTriggerPoint(targetLi, evt.clientX, evt.clientY);
            }
            return;
        }

        const activeSubmenu = activeLi.querySelector(":scope > .dropdown-submenu");
        const inActiveSubmenu = !!activeSubmenu?.contains(evt.target);
        const inActiveLi = activeLi.contains(evt.target);

        if (inActiveLi) {
            clearSubmenuTimers();
            if (inActiveSubmenu) {
                triggerTrail = [];
            } else {
                recordTriggerPoint(activeLi, evt.clientX, evt.clientY);
            }
            return;
        }

        const parentMenu = activeLi.closest(".dropdown-content");
        if (parentMenu && parentMenu.contains(evt.target)) {
            if (targetLi && targetLi !== activeLi) {
                if (closeSubmenuTimer) {
                    clearTimeout(closeSubmenuTimer);
                    closeSubmenuTimer = null;
                }
                const { inside, edgeX, opensLeft } = getSubmenuCorridorInfo(activeLi, evt.clientX, evt.clientY);
                if (inside) {
                    const progressed = hasMovedCloserToEdge(evt.clientX, edgeX, opensLeft);
                    scheduleSwitchSubmenu(activeLi, targetLi, SUBMENU_TRIANGLE_DEFER_MS, { refresh: progressed });
                } else {
                    scheduleSwitchSubmenu(activeLi, targetLi, SUBMENU_SWITCH_DELAY_MS, { refresh: false });
                }
                return;
            }

            if (switchSubmenuTimer) {
                clearTimeout(switchSubmenuTimer);
                switchSubmenuTimer = null;
                pendingSwitchLi = null;
            }
            const { inside, edgeX, opensLeft } = getSubmenuCorridorInfo(activeLi, evt.clientX, evt.clientY);
            if (inside) {
                const progressed = hasMovedCloserToEdge(evt.clientX, edgeX, opensLeft);
                scheduleCloseSubmenu(activeLi, SUBMENU_TRIANGLE_DEFER_MS, { refresh: progressed });
            } else {
                scheduleCloseSubmenu(activeLi, 220, { refresh: false });
            }
            return;
        }

        if (switchSubmenuTimer) {
            clearTimeout(switchSubmenuTimer);
            switchSubmenuTimer = null;
            pendingSwitchLi = null;
        }
        scheduleCloseSubmenu(activeLi, SUBMENU_CLOSE_DELAY_MS, { refresh: false });
    };

    document.addEventListener("pointerover", handleSubmenuPointer);
    document.addEventListener("pointermove", handleSubmenuPointer);
    document.documentElement.addEventListener("mouseleave", () => {
        const activeLi = getActiveSubmenuLi();
        if (activeLi) {
            scheduleCloseSubmenu(activeLi, SUBMENU_CLOSE_DELAY_MS, { refresh: false });
        }
    });

    // Ensure alignment runs with real layout geometry when <details.dropdown> toggles open, and clean up on close
    document.addEventListener("toggle", (evt) => {
        const details = evt.target;
        if (!details?.matches?.("details.dropdown")) return;
        if (details.open) {
            document.querySelectorAll("details.dropdown[open]").forEach((d) => {
                if (d !== details) {
                    closeAllSubmenus(d);
                    d.removeAttribute("open");
                }
            });
            positionDropdownAlignment(details);
        } else {
            closeAllSubmenus(details);
        }
    }, true);

    // Dropdown Outside Clicks (mutual-closing details folders natively)
    document.addEventListener("click", (evt) => {
        const details = evt.target.closest("details.dropdown");

        // Close other open details dropdowns when clicking a summary
        if (details && evt.target.closest("summary")) {
            document.querySelectorAll("details.dropdown[open]").forEach((d) => {
                if (d !== details) {
                    closeAllSubmenus(d);
                    d.removeAttribute("open");
                }
            });
        }

        // Clicked outside any dropdown
        if (!details) {
            document.querySelectorAll("details.dropdown[open]").forEach((d) => {
                closeAllSubmenus(d);
                d.removeAttribute("open");
            });
        }

        // Close dropdown when selecting options
        if (details && evt.target.closest(".dropdown-content a, .dropdown-content button")) {
            closeAllSubmenus(details);
            details.removeAttribute("open");
        }

        // Handle nested flyout submenu click toggling / pinning
        const submenuHeader = evt.target.closest(".dropdown-content li > div");
        if (submenuHeader) {
            const li = getSubmenuLi(submenuHeader);
            if (li) {
                if (li.classList.contains("open") && li.dataset.submenuPinned === "true") {
                    closeSubmenuLi(li);
                } else {
                    openSubmenuLi(li, { pin: true });
                }
                evt.preventDefault();
            }
        }

        // Select items if clicking inside a grid item card/row outside controls
        const item = evt.target.closest(".game-select-item");
        if (item && !evt.target.closest("a, button, input, select, form, .dropdown, details")) {
            const { gameId, sourceId } = item.dataset;
            if (gameId && sourceId) {
                Alpine.store("selection").toggle(gameId, sourceId, item);
            }
        }
    });

    // Clear selection on grid refreshes
    document.addEventListener("htmx:afterOnLoad", ({ detail }) => {
        if (detail?.target?.id === "games-grid") {
            Alpine.store("selection").clear();
        }
    });

    // Keyboard Escape closes dropdown folders and properties drawer
    document.addEventListener("keydown", ({ key }) => {
        if (key === "Escape") {
            closePropertiesDrawer();
            document.querySelectorAll("details.dropdown[open]").forEach((d) => {
                closeAllSubmenus(d);
                d.removeAttribute("open");
            });
        }
    });

    const ignoreModal = document.getElementById("ignore-modal");
    if (ignoreModal) {
        ignoreModal.addEventListener("close", () => {
            _currentIgnoreTarget = null;
        });
    }
});

// ── Game Properties Drawer Controls ─────────────────────────────────────────

window._drawerActiveTab = "details";
let _drawerOpen = false;

function switchDrawerTab(tabName) {
    const content = document.getElementById("game-properties-content");
    if (!content) return;
    const targetBtn = content.querySelector(`[data-tab-btn="${tabName}"]`);
    const resolvedTab = targetBtn ? tabName : "details";
    window._drawerActiveTab = resolvedTab;

    content.querySelectorAll("[data-tab-panel]").forEach((panel) => {
        panel.classList.toggle("hidden", panel.dataset.tabPanel !== resolvedTab);
    });

    content.querySelectorAll("[data-tab-btn]").forEach((btn) => {
        const isActive = btn.dataset.tabBtn === resolvedTab;
        btn.setAttribute("aria-selected", isActive ? "true" : "false");
        btn.classList.toggle("bg-base-100", isActive);
        btn.classList.toggle("text-primary", isActive);
        btn.classList.toggle("shadow-sm", isActive);
        btn.classList.toggle("font-bold", isActive);
        btn.classList.toggle("font-semibold", !isActive);
        btn.classList.toggle("text-base-content/65", !isActive);
    });
}

function openPropertiesDrawer() {
    _drawerOpen = true;
    window._drawerActiveTab = "details";
    const drawer = document.getElementById("game-properties-drawer");
    const backdrop = document.getElementById("properties-backdrop");
    if (drawer && backdrop) {
        drawer.classList.remove("translate-x-full", "pointer-events-none");
        backdrop.classList.remove("opacity-0", "pointer-events-none");
        backdrop.classList.add("opacity-100");
    }
    const content = document.getElementById("game-properties-content");
    if (content) {
        content.scrollTop = 0;
        const scrollable = content.querySelector(".overflow-y-auto");
        if (scrollable) scrollable.scrollTop = 0;
    }
}

function closePropertiesDrawer() {
    _drawerOpen = false;
    if (_priorityDrag) {
        _finishPriorityDrag();
    }
    const drawer = document.getElementById("game-properties-drawer");
    const backdrop = document.getElementById("properties-backdrop");
    const content = document.getElementById("game-properties-content");
    if (drawer && backdrop) {
        drawer.classList.add("translate-x-full", "pointer-events-none");
        backdrop.classList.remove("opacity-100");
        backdrop.classList.add("opacity-0", "pointer-events-none");
    }
    if (content) {
        content.innerHTML = "";
    }
    _drawerInitialState = "";
}

document.addEventListener("htmx:afterSwap", (e) => {
    if (e.detail?.target?.id === "game-properties-content") {
        if (!_drawerOpen) {
            e.detail.target.innerHTML = "";
            _drawerInitialState = "";
            return;
        }
        switchDrawerTab(window._drawerActiveTab || "details");
        initDrawerFormControls();
        const scrollable = e.detail.target.querySelector(".overflow-y-auto");
        if (scrollable) scrollable.scrollTop = 0;
    }
});

document.addEventListener("htmx:responseError", (e) => {
    if (e.detail?.target?.id === "game-properties-content") {
        const reqPath = String(e.detail?.requestConfig?.path || "");
        const verb = String(e.detail?.requestConfig?.verb || "").toLowerCase();
        if (verb === "get" || reqPath.endsWith("/properties")) {
            closePropertiesDrawer();
        }
    }
});

// ── Ignore Game Modal Controls ──────────────────────────────────────────────

let _currentIgnoreTarget = null;

function openIgnoreModal(sourceId, gameId, gameName) {
    _currentIgnoreTarget = { sourceId, gameId };
    const nameEl = document.getElementById("ignore-modal-game-name");
    const reasonInput = document.getElementById("ignore-modal-reason");
    const modal = document.getElementById("ignore-modal");
    if (nameEl) nameEl.textContent = gameName || gameId;
    if (reasonInput) reasonInput.value = "";
    if (modal) modal.showModal();
}

function _extractApiErrorMessage(data, fallback) {
    if (data?.error?.message) return String(data.error.message);
    if (typeof data?.detail === "string" && data.detail) return data.detail;
    if (typeof data?.message === "string" && data.message) return data.message;
    return fallback;
}

async function submitApiAction(method, url, body = null) {
    if (!url) {
        showToast("Action not available", "warning");
        return null;
    }
    try {
        const res = await fetch(url, {
            method: method || "POST",
            headers: { "Content-Type": "application/json" },
            body: method === "GET" || method === "HEAD" ? undefined : JSON.stringify(body ?? {}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            const msg = _extractApiErrorMessage(data, `Server error (${res.status})`);
            showToast(msg, "error");
            return null;
        }
        if (data && data.id && data.status) {
            if (typeof window.handleJobApiResponse === "function") {
                window.handleJobApiResponse(data);
            }
        } else {
            if (typeof htmx !== "undefined" && data?.status !== "launched") {
                htmx.trigger(document.body, "gameUpdated");
            }
            if (data?.status === "ignored") {
                showToast("Game ignored", "info");
            } else if (data?.status === "unignored") {
                showToast("Removed from ignores", "info");
            } else if (data?.status === "launched") {
                showToast("Game launched", "info");
            }
        }
        return data;
    } catch (_) {
        showToast("Couldn't reach GameBox server", "error");
        return null;
    }
}

window.submitApiAction = submitApiAction;

document.addEventListener("click", (event) => {
    const trigger = event.target.closest("[data-api-url]");
    if (!trigger) return;
    event.preventDefault();
    const details = trigger.closest("details.dropdown[open]");
    if (details) details.removeAttribute("open");
    const method = trigger.dataset.apiMethod || "POST";
    const url = trigger.dataset.apiUrl;
    let body = {};
    if (trigger.dataset.apiBody) {
        try {
            body = JSON.parse(trigger.dataset.apiBody);
        } catch (_) {
            body = {};
        }
    }
    submitApiAction(method, url, body);
});

function confirmIgnoreGame() {
    if (!_currentIgnoreTarget) return;
    const { sourceId, gameId } = _currentIgnoreTarget;
    const reasonInput = document.getElementById("ignore-modal-reason");
    const reason = reasonInput?.value?.trim() || "Manual ignore";
    const modal = document.getElementById("ignore-modal");
    if (modal) modal.close();

    submitApiAction(
        "POST",
        `/api/v1/games/${encodeURIComponent(sourceId)}/${encodeURIComponent(gameId)}/ignore`,
        { reason }
    );
}

// ── Drawer Dirty Tracking, Linked ID Sync & Priority Drag-Reorder ───────────

let _drawerInitialState = "";
let _priorityDrag = null;

function serializeDrawerFormState(form) {
    if (!form) return "";
    const entries = [];
    form.querySelectorAll("input, textarea, select").forEach((el) => {
        if (!el.name || el.disabled || el.readOnly) return;
        const val =
            el.type === "checkbox" || el.type === "radio"
                ? el.checked
                    ? el.value || "on"
                    : "__unchecked__"
                : el.value;
        entries.push([el.name, val]);
    });
    return JSON.stringify(entries);
}

function setDrawerUpdateEnabled(enabled) {
    const btn = document.getElementById("drawer-update-btn");
    if (!btn) return;
    btn.disabled = !enabled;
    btn.classList.toggle("btn-disabled", !enabled);
    btn.classList.toggle("opacity-50", !enabled);
    btn.classList.toggle("cursor-not-allowed", !enabled);
}

function checkDrawerDirtyState() {
    const form = document.getElementById("game-properties-form");
    if (!form) return;
    setDrawerUpdateEnabled(serializeDrawerFormState(form) !== _drawerInitialState);
}

function addDrawerWebLinkField() {
    const select = document.getElementById("drawer-add-web-link-select");
    const container = document.getElementById("drawer-extra-web-links");
    if (!select || !container) return;
    const opt = select.options[select.selectedIndex];
    const key = (opt?.dataset?.key || select.value || "").replace(/^web_link_/, "").trim();
    if (!key) return;

    const fieldKey = `web_link_${key}`;
    const existing = container.querySelector(`input[name="${CSS.escape(fieldKey)}"]`);
    if (existing) {
        container.classList.remove("hidden");
        existing.focus();
        return;
    }

    const labelText = opt?.dataset?.label || key.replace(/_/g, " ");
    const wrapper = document.createElement("div");
    const header = document.createElement("div");
    header.className = "flex items-center justify-between gap-2 py-1";
    const label = document.createElement("label");
    label.className = "text-[11px] font-semibold text-base-content/75 truncate";
    label.textContent = labelText;
    header.appendChild(label);

    const input = document.createElement("input");
    input.type = "url";
    input.name = fieldKey;
    input.value = "";
    input.placeholder = "https://...";
    input.className = "input input-sm input-bordered w-full text-xs";

    wrapper.appendChild(header);
    wrapper.appendChild(input);
    container.classList.remove("hidden");
    container.appendChild(wrapper);

    if (opt) opt.remove();
    select.selectedIndex = 0;
    if (select.options.length <= 1) {
        select.closest("div")?.classList.add("hidden");
    }
    input.focus();
    checkDrawerDirtyState();
}

window.addDrawerWebLinkField = addDrawerWebLinkField;

function initDrawerFormControls() {
    if (_priorityDrag) {
        _finishPriorityDrag();
    }
    const form = document.getElementById("game-properties-form");
    if (!form) {
        _drawerInitialState = "";
        return;
    }
    form.querySelectorAll("[data-priority-list]").forEach(updatePriorityRanks);
    _drawerInitialState = serializeDrawerFormState(form);
    setDrawerUpdateEnabled(false);
}

function syncProviderLinkInputs(sourceInput) {
    const form = sourceInput?.closest("#game-properties-form");
    const prov = sourceInput?.dataset?.providerLink;
    if (!form || !prov) return;
    form.querySelectorAll("input[data-provider-link]").forEach((peer) => {
        if (peer !== sourceInput && peer.dataset.providerLink === prov && peer.value !== sourceInput.value) {
            peer.value = sourceInput.value;
        }
    });
}

function updatePriorityRanks(list) {
    if (!list) return;
    list.querySelectorAll("[data-priority-row]").forEach((row, index) => {
        const rankEl = row.querySelector("[data-priority-rank]");
        if (rankEl) rankEl.textContent = String(index + 1);
    });
}

function _finishPriorityDrag() {
    if (!_priorityDrag) return;
    const { row, list, pointerId } = _priorityDrag;
    _priorityDrag = null;
    try {
        row.releasePointerCapture?.(pointerId);
    } catch (_err) {
        // Ignore if capture was already released.
    }
    row.classList.remove("opacity-60", "ring-1", "ring-primary/50");
    document.body.style.cursor = "";
    updatePriorityRanks(list);
    checkDrawerDirtyState();
}

document.addEventListener("DOMContentLoaded", initDrawerFormControls);

document.addEventListener("input", (e) => {
    const form = e.target?.closest?.("#game-properties-form");
    if (!form) return;
    if (e.target.matches("input[data-provider-link]")) {
        syncProviderLinkInputs(e.target);
    }
    checkDrawerDirtyState();
});

document.addEventListener("change", (e) => {
    if (!e.target?.closest?.("#game-properties-form")) return;
    if (e.target.matches("input[data-provider-link]")) {
        syncProviderLinkInputs(e.target);
    }
    checkDrawerDirtyState();
});

document.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    const row = e.target?.closest?.("[data-priority-row]");
    if (!row || e.target?.closest?.("input, textarea, select, a, button")) return;
    const list = row.closest("[data-priority-list]");
    if (!list) return;
    e.preventDefault();
    _priorityDrag = { row, list, pointerId: e.pointerId };
    row.classList.add("opacity-60", "ring-1", "ring-primary/50");
    document.body.style.cursor = "grabbing";
    try {
        row.setPointerCapture?.(e.pointerId);
    } catch (_err) {
        // Fallback still tracks pointermove on document.
    }
});

document.addEventListener("pointermove", (e) => {
    if (!_priorityDrag || e.pointerId !== _priorityDrag.pointerId) return;
    const { row, list } = _priorityDrag;
    const others = Array.from(list.querySelectorAll("[data-priority-row]")).filter((r) => r !== row);
    const nextRow = others.find((other) => {
        const rect = other.getBoundingClientRect();
        return e.clientY < rect.top + rect.height / 2;
    });
    if (nextRow) {
        if (row.nextElementSibling !== nextRow) {
            nextRow.before(row);
            updatePriorityRanks(list);
            checkDrawerDirtyState();
        }
    } else if (list.lastElementChild !== row) {
        list.appendChild(row);
        updatePriorityRanks(list);
        checkDrawerDirtyState();
    }
});

document.addEventListener("pointerup", (e) => {
    if (_priorityDrag && e.pointerId === _priorityDrag.pointerId) {
        _finishPriorityDrag();
    }
});

document.addEventListener("pointercancel", (e) => {
    if (_priorityDrag && e.pointerId === _priorityDrag.pointerId) {
        _finishPriorityDrag();
    }
});

window.addEventListener("blur", _finishPriorityDrag);

async function openGameDirectory(sourceId, gameId, target) {
    try {
        const res = await fetch(
            `/api/v1/games/${encodeURIComponent(sourceId)}/${encodeURIComponent(gameId)}/open-dir`,
            {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ target }),
            },
        );
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            showToast(_extractApiErrorMessage(data, "Couldn't open folder"), "warning");
        }
    } catch (_err) {
        showToast("Couldn't open folder", "error");
    }
}
