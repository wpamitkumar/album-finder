const state = {
  token: localStorage.getItem("af_token") || "",
  user: null,
  groups: [],
  activeGroupId: localStorage.getItem("af_group_id") || "",
  activeView: "featured",
  activePersonId: null,
  activeMoment: null,
  activeLocation: null,
  searchQuery: "",
  photos: [],
  hasMore: false,
  people: [],
  places: [],
  placePins: [],
  featured: { featured_people: [], moments: [] },
  lightboxPhoto: null,
  showFaceBoxes: true,
  slideshowIndex: 0,
  slideshowPlaying: true,
  slideshowTimer: null,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function showToast(msg) {
  const toast = $("#toast");
  toast.textContent = msg;
  toast.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => toast.classList.add("hidden"), 3200);
}

function mediaUrl(kind, id) {
  return `/api/media/${kind}/${encodeURIComponent(id)}`;
}

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (state.token) {
    headers.set("Authorization", `Bearer ${state.token}`);
  }
  if (options.body && !(options.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const res = await fetch(path, { ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 401 && state.token) {
      logout();
    }
    throw new Error(data.detail || `Request failed (${res.status})`);
  }
  return data;
}

function logout() {
  fetch("/api/auth/logout", { method: "POST" }).catch(() => {});
  state.token = "";
  state.user = null;
  state.groups = [];
  state.activeGroupId = "";
  localStorage.removeItem("af_token");
  localStorage.removeItem("af_group_id");
  renderAuthOrApp();
}

async function bootstrap() {
  initTheme();
  bindEvents();
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/static/sw.js").catch(() => {});
  }

  if (!state.token) {
    renderAuthOrApp();
    return;
  }

  try {
    const me = await api("/api/auth/me");
    state.user = me.user;
    await loadGroups();
    renderAuthOrApp();
  } catch {
    logout();
  }
}

function initTheme() {
  const saved = localStorage.getItem("af_theme");
  if (saved) {
    document.documentElement.dataset.theme = saved;
  }
}

function renderAuthOrApp() {
  const isAuthed = Boolean(state.token && state.user);
  $("#auth-view").classList.toggle("hidden", isAuthed);
  $("#app-view").classList.toggle("hidden", !isAuthed);
  if (isAuthed) {
    $("#user-display-name").textContent = state.user.display_name;
  }
}

async function loadGroups() {
  const data = await api("/api/groups");
  state.groups = data.groups || [];
  if (!state.groups.length) {
    state.activeGroupId = "";
    state.photos = [];
    state.people = [];
    state.featured = { featured_people: [], moments: [] };
    renderGroupSelector();
    renderFeaturedView();
    renderPeopleView();
    renderAllPhotosView();
    return;
  }

  const exists = state.groups.some((g) => g.id === state.activeGroupId);
  if (!exists) {
    state.activeGroupId = state.groups[0].id;
  }
  localStorage.setItem("af_group_id", state.activeGroupId);
  renderGroupSelector();
  await loadGroupData();
}

const ROLE_RANK = { viewer: 1, contributor: 2, admin: 3 };

function activeGroup() {
  return state.groups.find((g) => g.id === state.activeGroupId) || null;
}

function activeRole() {
  return activeGroup()?.role || "viewer";
}

function hasMinRole(minRole) {
  return (ROLE_RANK[activeRole()] || 0) >= (ROLE_RANK[minRole] || 1);
}

function renderGroupSelector() {
  const sel = $("#group-select");
  sel.innerHTML = "";
  for (const g of state.groups) {
    const opt = document.createElement("option");
    opt.value = g.id;
    opt.textContent = `${g.name} (${g.photo_count})`;
    opt.selected = g.id === state.activeGroupId;
    sel.appendChild(opt);
  }
  const active = activeGroup();
  $("#invite-code-label").textContent = active ? active.invite_code : "—";
  $("#group-role-badge").textContent = activeRole();
  $("#group-drive-label").textContent = active?.storage_drive || "Default";

  const canContribute = hasMinRole("contributor");
  const isAdmin = hasMinRole("admin");
  $("#btn-copy-invite").classList.toggle("hidden", !isAdmin);
  $("#upload-label").classList.toggle("hidden", !canContribute);
  $("#btn-rescan-faces").classList.toggle("hidden", !isAdmin);
  $("#btn-open-merge").classList.toggle("hidden", !isAdmin);
  $("#add-member-form").classList.toggle("hidden", !isAdmin);
  $("#invites-section").classList.toggle("hidden", !isAdmin);
  $("#import-section").classList.toggle("hidden", !isAdmin);
  $("#health-section").classList.toggle("hidden", !isAdmin);
  $("#btn-delete-group").classList.toggle("hidden", !isAdmin);
}

async function loadGroupData(append = false) {
  if (!state.activeGroupId) return;
  const gid = state.activeGroupId;

  const params = new URLSearchParams();
  if (state.activePersonId) params.set("person_id", state.activePersonId);
  if (state.activeMoment && !state.activePersonId) params.set("moment", state.activeMoment);
  if (state.activeLocation) params.set("location", state.activeLocation);
  if (state.searchQuery) params.set("q", state.searchQuery);
  params.set("limit", "60");
  params.set("offset", String(append ? state.photos.length : 0));
  const qs = `?${params.toString()}`;

  if (append) {
    const photosRes = await api(`/api/groups/${gid}/photos${qs}`);
    state.photos = [...state.photos, ...(photosRes.photos || [])];
    state.hasMore = Boolean(photosRes.has_more);
    renderFeaturedView();
    renderAllPhotosView();
    return;
  }

  const [featured, people, photos, places] = await Promise.all([
    api(`/api/groups/${gid}/featured`),
    api(`/api/groups/${gid}/people`),
    api(`/api/groups/${gid}/photos${qs}`),
    api(`/api/groups/${gid}/places`),
  ]);

  state.featured = featured;
  state.people = people.people || [];
  state.photos = photos.photos || [];
  state.hasMore = Boolean(photos.has_more);
  state.places = places.places || [];
  state.placePins = places.pins || [];

  renderFilterBanner();
  renderFeaturedView();
  renderPeopleView();
  renderPlacesView();
  renderAllPhotosView();
  if (state.activeView === "members") {
    await loadMembers();
  }
}

function renderFilterBanner() {
  const banner = $("#filter-banner");
  const avatar = $("#filter-avatar");
  const renameBtn = $("#btn-rename-active-person");

  if (state.activePersonId) {
    const person = state.people.find((p) => p.id === state.activePersonId);
    banner.classList.remove("hidden");
    $("#filter-title").textContent = person ? person.name : "Person Album";
    $("#filter-subtitle").textContent = `${state.photos.length} photo(s) in this group`;
    if (person?.cover_face_id) {
      avatar.src = mediaUrl("faces", person.cover_face_id);
      avatar.classList.remove("hidden");
    } else {
      avatar.classList.add("hidden");
    }
    renameBtn.classList.toggle("hidden", !hasMinRole("admin"));
  } else if (state.activeLocation || state.searchQuery || state.activeMoment) {
    banner.classList.remove("hidden");
    avatar.classList.add("hidden");
    renameBtn.classList.add("hidden");
    const titles = {
      favorites: "Favorites",
      together: "Group Moments",
      solo: "Solo Portraits",
      videos: "Videos",
      on_this_day: "On This Day",
      recent: "Recent Highlights",
      scenery: "No Faces Detected",
    };
    const title = state.activeLocation
      ? `Place: ${state.activeLocation}`
      : state.searchQuery
        ? `Search: "${state.searchQuery}"`
        : titles[state.activeMoment] || "Filtered Photos";
    $("#filter-title").textContent = title;
    $("#filter-subtitle").textContent = `${state.photos.length} item(s)`;
  } else {
    banner.classList.add("hidden");
  }
}

function renderFeaturedView() {
  const isFiltered = Boolean(state.activePersonId || state.activeMoment);
  $("#moments-section").classList.toggle("hidden", isFiltered || !state.featured.moments.length);
  $("#featured-people-section").classList.toggle(
    "hidden",
    isFiltered || !state.featured.featured_people.length
  );

  // Moments cards
  const momentsGrid = $("#moments-grid");
  momentsGrid.innerHTML = "";
  for (const m of state.featured.moments) {
    const card = document.createElement("article");
    card.className = "moment-card";
    card.style.background = m.accent;
    card.innerHTML = `
      <img src="${mediaUrl("thumbs", m.cover_photo_id)}" alt="${escapeHtml(m.title)}" loading="lazy" decoding="async" />
      <div class="moment-overlay">
        <h3>${escapeHtml(m.title)}</h3>
        <p>${escapeHtml(m.subtitle)}</p>
      </div>
    `;
    card.addEventListener("click", () => {
      state.activePersonId = null;
      state.activeMoment = m.id === "recent" ? null : m.id;
      if (m.id === "recent") {
        switchView("photos");
      } else {
        loadGroupData();
      }
    });
    momentsGrid.appendChild(card);
  }

  // Featured People strip
  const strip = $("#featured-people-strip");
  strip.innerHTML = "";
  for (const p of state.featured.featured_people) {
    const item = document.createElement("div");
    item.className = "person-avatar-card";
    item.innerHTML = `
      <div class="person-avatar-ring">
        <img src="${mediaUrl("faces", p.cover_face_id)}" alt="${escapeHtml(p.name)}" loading="lazy" decoding="async" />
      </div>
      <div class="person-avatar-name">${escapeHtml(p.name)}</div>
      <div class="person-avatar-count">${p.photo_count} photo${p.photo_count === 1 ? "" : "s"}</div>
    `;
    item.addEventListener("click", () => openPersonAlbum(p.id));
    strip.appendChild(item);
  }

  $("#photo-count-badge").textContent = `${state.photos.length}${state.hasMore ? "+" : ""} item${state.photos.length === 1 ? "" : "s"}`;
  renderPhotoGrid($("#featured-photos-grid"), state.photos);
  $("#btn-load-more-featured").classList.toggle("hidden", !state.hasMore);
  updateEmptyState();
}

function renderPeopleView() {
  const grid = $("#people-grid");
  grid.innerHTML = "";

  for (const p of state.people) {
    const card = document.createElement("article");
    card.className = "person-album-card";
    const coverSrc = p.cover_face_id ? mediaUrl("faces", p.cover_face_id) : "";
    card.innerHTML = `
      <img class="person-album-cover" src="${coverSrc}" alt="${escapeHtml(p.name)}" loading="lazy" decoding="async" />
      <div class="person-album-body">
        <div style="min-width:0">
          <h3>${escapeHtml(p.name)}</h3>
          <p>${p.photo_count} photo${p.photo_count === 1 ? "" : "s"}</p>
        </div>
        ${hasMinRole("admin") ? '<button type="button" class="btn btn-ghost btn-xs rename-btn">Rename</button>' : ""}
      </div>
    `;
    card.querySelector(".person-album-cover").addEventListener("click", () => openPersonAlbum(p.id));
    card.querySelector(".rename-btn")?.addEventListener("click", () => openRenameDialog(p));
    grid.appendChild(card);
  }
  updateEmptyState();
}

function renderPlacesView() {
  const mapCard = $("#places-map-card");
  const svg = $("#places-world-svg");
  const grid = $("#places-grid");
  grid.innerHTML = "";

  // Clear existing pin circles
  Array.from(svg.querySelectorAll("circle")).forEach((c) => c.remove());

  if (state.placePins.length) {
    mapCard.classList.remove("hidden");
    for (const pin of state.placePins) {
      const cx = ((pin.lon + 180) / 360) * 720;
      const cy = ((90 - pin.lat) / 180) * 360;
      const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      circle.setAttribute("cx", cx.toFixed(1));
      circle.setAttribute("cy", cy.toFixed(1));
      circle.setAttribute("r", "5.5");
      circle.setAttribute("fill", "#ec4899");
      circle.setAttribute("stroke", "#fff");
      circle.setAttribute("stroke-width", "1.5");
      circle.style.cursor = "pointer";
      const titleEl = document.createElementNS("http://www.w3.org/2000/svg", "title");
      titleEl.textContent = pin.location_name || pin.original_name;
      circle.appendChild(titleEl);
      circle.addEventListener("click", () => {
        if (pin.location_name) {
          state.activeLocation = pin.location_name;
          state.activePersonId = null;
          state.activeMoment = null;
          switchView("featured", false);
          loadGroupData();
        }
      });
      svg.appendChild(circle);
    }
  } else {
    mapCard.classList.add("hidden");
  }

  for (const pl of state.places) {
    const card = document.createElement("article");
    card.className = "moment-card";
    card.innerHTML = `
      <img src="${mediaUrl("thumbs", pl.cover_photo_id)}" alt="${escapeHtml(pl.location_name)}" loading="lazy" decoding="async" />
      <div class="moment-overlay">
        <h3>${escapeHtml(pl.location_name || "Unknown Location")}</h3>
        <p>${pl.photo_count} photo(s)</p>
      </div>
    `;
    card.addEventListener("click", () => {
      state.activeLocation = pl.location_name;
      state.activePersonId = null;
      state.activeMoment = null;
      switchView("featured", false);
      loadGroupData();
    });
    grid.appendChild(card);
  }
  updateEmptyState();
}

function renderAllPhotosView() {
  renderPhotoGrid($("#all-photos-grid"), state.photos);
  $("#btn-load-more-all").classList.toggle("hidden", !state.hasMore);
  updateEmptyState();
}

function renderPhotoGrid(container, photos) {
  container.innerHTML = "";
  for (const photo of photos) {
    const tile = document.createElement("div");
    tile.className = "photo-tile";

    const names = [...new Set((photo.faces || []).map((f) => f.person_name))];
    const badgeText =
      names.length > 0
        ? names.slice(0, 2).join(", ") + (names.length > 2 ? ` +${names.length - 2}` : "")
        : "";

    tile.innerHTML = `
      <img src="${mediaUrl("thumbs", photo.id)}" alt="${escapeHtml(photo.original_name)}" loading="lazy" decoding="async" />
      ${photo.is_favorite ? '<span class="fav-badge">♥</span>' : ""}
      ${photo.media_type === "video" ? '<span class="video-badge">▶ Video</span>' : ""}
      ${
        badgeText
          ? `<div class="photo-face-badge"><span class="face-pill">${escapeHtml(badgeText)}</span></div>`
          : ""
      }
    `;
    tile.addEventListener("click", () => openLightbox(photo));
    container.appendChild(tile);
  }
}

function updateEmptyState() {
  let empty = false;
  if (state.activeView === "featured" || state.activeView === "photos") {
    empty = state.photos.length === 0;
  } else if (state.activeView === "people") {
    empty = state.people.length === 0;
  } else if (state.activeView === "places") {
    empty = state.places.length === 0;
  }
  $("#empty-state").classList.toggle("hidden", !empty);
}

async function loadMembers() {
  if (!state.activeGroupId) return;
  const data = await api(`/api/groups/${state.activeGroupId}/members`);
  const list = $("#members-list");
  list.innerHTML = "";
  const isAdmin = hasMinRole("admin");

  for (const m of data.members || []) {
    const isSelf = m.id === state.user?.id;
    const card = document.createElement("div");
    card.className = "member-card";
    card.innerHTML = `
      <div>
        <strong>${escapeHtml(m.display_name)}${isSelf ? " (You)" : ""}</strong>
        <span class="muted">@${escapeHtml(m.username)}</span>
      </div>
      <div class="member-actions">
        ${
          isAdmin
            ? `<select class="member-role-select" aria-label="Role for ${escapeHtml(m.username)}">
                <option value="admin" ${m.role === "admin" ? "selected" : ""}>Admin</option>
                <option value="contributor" ${m.role === "contributor" ? "selected" : ""}>Contributor</option>
                <option value="viewer" ${m.role === "viewer" ? "selected" : ""}>Viewer</option>
              </select>`
            : `<span class="role-badge">${escapeHtml(m.role)}</span>`
        }
        ${
          isAdmin || isSelf
            ? `<button type="button" class="btn btn-danger btn-xs remove-member-btn">${isSelf ? "Leave" : "Remove"}</button>`
            : ""
        }
      </div>
    `;

    card.querySelector(".member-role-select")?.addEventListener("change", async (e) => {
      try {
        await api(`/api/groups/${state.activeGroupId}/members/${m.id}`, {
          method: "PATCH",
          body: JSON.stringify({ role: e.target.value }),
        });
        showToast(`Updated @${m.username} to ${e.target.value}`);
        await loadGroups();
      } catch (err) {
        showToast(err.message);
        await loadMembers();
      }
    });

    card.querySelector(".remove-member-btn")?.addEventListener("click", async () => {
      try {
        await api(`/api/groups/${state.activeGroupId}/members/${m.id}`, { method: "DELETE" });
        showToast(isSelf ? "Left group" : `Removed @${m.username}`);
        await loadGroups();
      } catch (err) {
        showToast(err.message);
      }
    });

    list.appendChild(card);
  }

  if (isAdmin) {
    await Promise.all([loadInvites(), loadStorageHealth()]);
  }
}

async function loadStorageHealth() {
  if (!state.activeGroupId) return;
  try {
    const data = await api(`/api/groups/${state.activeGroupId}/storage-health`);
    const drivesText = (data.drives || []).map((d) => `${d.name}: ${d.free_gb}/${d.total_gb} GB free`).join(" · ");
    $("#storage-health-summary").textContent =
      `Group media: ${data.group_usage_mb} MB · DB: ${data.db_size_mb} MB · ${drivesText}`;

    const list = $("#backups-list");
    list.innerHTML = "";
    for (const b of data.backups || []) {
      const card = document.createElement("div");
      card.className = "member-card";
      card.innerHTML = `
        <div>
          <strong>${escapeHtml(b.filename)}</strong>
          <span class="muted">${b.size_mb} MB · ${new Date(b.created_at).toLocaleString()}</span>
        </div>
      `;
      list.appendChild(card);
    }
  } catch {
    // Non-admin or unavailable
  }
}

async function loadInvites() {
  if (!state.activeGroupId) return;
  const data = await api(`/api/groups/${state.activeGroupId}/invites`);
  const list = $("#invites-list");
  list.innerHTML = "";
  for (const inv of data.invites || []) {
    const used = Boolean(inv.used_by);
    const card = document.createElement("div");
    card.className = "member-card";
    card.innerHTML = `
      <div>
        <strong><code>${escapeHtml(inv.code)}</code> · <span class="role-badge">${escapeHtml(inv.role)}</span></strong>
        <span class="muted">
          ${inv.invited_label ? `For: ${escapeHtml(inv.invited_label)} · ` : ""}${
            used ? `Used by @${escapeHtml(inv.used_by_username || "user")}` : "Unused (single-use)"
          }
        </span>
      </div>
      <div class="member-actions">
        ${!used ? '<button type="button" class="btn btn-ghost btn-xs copy-inv-btn">Copy</button>' : ""}
        <button type="button" class="btn btn-danger btn-xs revoke-inv-btn">${used ? "Remove" : "Revoke"}</button>
      </div>
    `;
    card.querySelector(".copy-inv-btn")?.addEventListener("click", async () => {
      await navigator.clipboard?.writeText(inv.code).catch(() => {});
      showToast(`Copied invite code ${inv.code}`);
    });
    card.querySelector(".revoke-inv-btn").addEventListener("click", async () => {
      try {
        await api(`/api/groups/${state.activeGroupId}/invites/${inv.id}`, { method: "DELETE" });
        await loadInvites();
        showToast("Invite removed");
      } catch (err) {
        showToast(err.message);
      }
    });
    list.appendChild(card);
  }
}

function openPersonAlbum(clusterId) {
  state.activePersonId = clusterId;
  state.activeMoment = null;
  switchView("featured", false);
  loadGroupData();
}

function switchView(viewName, reload = true) {
  state.activeView = viewName;
  $$(".nav-pill").forEach((b) => b.classList.toggle("active", b.dataset.view === viewName));
  $$(".view-section").forEach((s) => s.classList.add("hidden"));
  $(`#view-${viewName}`).classList.remove("hidden");

  if (viewName === "members") {
    loadMembers();
  } else if (reload) {
    loadGroupData();
  }
  updateEmptyState();
}

function openLightbox(photo) {
  state.lightboxPhoto = photo;
  $("#lightbox-title").textContent = photo.original_name;
  const dateStr = photo.taken_at ? ` · ${new Date(photo.taken_at).toLocaleDateString()}` : "";
  const locStr = photo.location_name ? ` · ${photo.location_name}` : "";
  $("#lightbox-uploader").textContent = `by ${photo.uploader_name}${dateStr}${locStr}`;
  $("#btn-fav-photo").textContent = photo.is_favorite ? "♥ Favorited" : "♡ Favorite";
  const img = $("#lightbox-img");
  const vid = $("#lightbox-video");
  const fullUrl = mediaUrl("photos", photo.id);

  if (photo.media_type === "video") {
    img.classList.add("hidden");
    vid.classList.remove("hidden");
    vid.src = fullUrl;
    $("#btn-toggle-boxes").classList.add("hidden");
  } else {
    vid.pause();
    vid.removeAttribute("src");
    vid.classList.add("hidden");
    img.classList.remove("hidden");
    img.src = fullUrl;
    $("#btn-toggle-boxes").classList.remove("hidden");
  }

  const dlBtn = $("#btn-download-photo");
  dlBtn.href = mediaUrl("download", photo.id);
  dlBtn.download = photo.original_name || "photo";

  const canModify = hasMinRole("admin") || (hasMinRole("contributor") && photo.uploaded_by === state.user?.id);
  $("#btn-edit-photo").classList.toggle("hidden", !canModify);
  $("#btn-delete-photo").classList.toggle("hidden", !canModify);

  const chips = $("#lightbox-people-chips");
  chips.innerHTML = "";
  if (photo.faces && photo.faces.length) {
    for (const f of photo.faces) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip";
      chip.textContent = f.person_name;
      chip.addEventListener("click", () => {
        $("#lightbox-dialog").close();
        openPersonAlbum(f.cluster_id);
      });
      chips.appendChild(chip);
    }
  } else {
    chips.innerHTML = `<span class="muted">No faces detected in this photo</span>`;
  }

  renderFaceBoxes();
  loadComments(photo.id);
  $("#lightbox-dialog").showModal();
}

async function loadComments(photoId) {
  const list = $("#comments-list");
  list.innerHTML = "";
  try {
    const data = await api(`/api/groups/${state.activeGroupId}/photos/${photoId}/comments`);
    for (const c of data.comments || []) {
      const row = document.createElement("div");
      row.className = "comment-item";
      const canDel = hasMinRole("admin") || c.user_id === state.user?.id;
      row.innerHTML = `
        <div><strong>${escapeHtml(c.display_name)}</strong>: ${escapeHtml(c.body)}</div>
        ${canDel ? '<button type="button" class="btn btn-ghost btn-xs del-cmt">✕</button>' : ""}
      `;
      row.querySelector(".del-cmt")?.addEventListener("click", async () => {
        try {
          await api(`/api/groups/${state.activeGroupId}/comments/${c.id}`, { method: "DELETE" });
          await loadComments(photoId);
        } catch (err) {
          showToast(err.message);
        }
      });
      list.appendChild(row);
    }
  } catch {
    // Ignore
  }
}

function startSlideshow() {
  const imageItems = state.photos.filter((p) => p.media_type !== "video");
  if (!imageItems.length) {
    showToast("No photos available for slideshow.");
    return;
  }
  state.slideshowIndex = 0;
  state.slideshowPlaying = true;
  $("#btn-slide-play").textContent = "Pause";
  renderSlideFrame(imageItems);
  $("#slideshow-dialog").showModal();
  clearInterval(state.slideshowTimer);
  state.slideshowTimer = setInterval(() => {
    if (state.slideshowPlaying) {
      state.slideshowIndex = (state.slideshowIndex + 1) % imageItems.length;
      renderSlideFrame(imageItems);
    }
  }, 4000);
}

function renderSlideFrame(imageItems) {
  const item = imageItems[state.slideshowIndex];
  if (!item) return;
  $("#slideshow-img").src = mediaUrl("photos", item.id);
  $("#slideshow-counter").textContent = `${state.slideshowIndex + 1} / ${imageItems.length}`;
  const names = [...new Set((item.faces || []).map((f) => f.person_name))].join(", ");
  const parts = [item.original_name, names, item.location_name].filter(Boolean);
  $("#slideshow-caption").textContent = parts.join(" · ");
}

function renderFaceBoxes() {
  const layer = $("#face-boxes-layer");
  layer.innerHTML = "";
  const photo = state.lightboxPhoto;
  if (!photo || !state.showFaceBoxes || photo.media_type === "video") return;

  for (const f of photo.faces || []) {
    const box = document.createElement("div");
    box.className = "face-box";
    box.style.left = `${f.box_x * 100}%`;
    box.style.top = `${f.box_y * 100}%`;
    box.style.width = `${f.box_w * 100}%`;
    box.style.height = `${f.box_h * 100}%`;
    box.innerHTML = `<span class="face-box-label">${escapeHtml(f.person_name)}</span>`;
    box.addEventListener("click", (e) => {
      e.stopPropagation();
      $("#lightbox-dialog").close();
      openPersonAlbum(f.cluster_id);
    });
    layer.appendChild(box);
  }
}

function openRenameDialog(person) {
  const form = $("#rename-person-form");
  form.elements.cluster_id.value = person.id;
  form.elements.name.value = person.name;
  $("#rename-person-dialog").showModal();
}

async function pollUploadJob(groupId, jobId) {
  const banner = $("#upload-banner");
  banner.classList.remove("hidden");
  try {
    while (state.token) {
      const res = await api(`/api/groups/${groupId}/jobs/${jobId}`);
      const job = res.job;
      $("#upload-status-text").textContent =
        `Processing ${job.processed_files}/${job.total_files} • ` +
        `${job.faces_detected} face(s) • ${job.skipped_duplicates} duplicate(s) skipped`;
      if (job.status === "done" || job.status === "failed") {
        if (job.status === "failed") {
          showToast(`Import failed: ${job.error || "Unknown error"}`);
        } else {
          showToast(
            `Finished: ${job.processed_files - job.skipped_duplicates} added, ` +
              `${job.faces_detected} face(s) found, ${job.skipped_duplicates} duplicate(s) skipped`
          );
        }
        await loadGroups();
        break;
      }
      await new Promise((r) => setTimeout(r, 900));
    }
  } finally {
    banner.classList.add("hidden");
  }
}

async function handleFileUpload(fileList) {
  if (!fileList || !fileList.length || !state.activeGroupId) return;
  const formData = new FormData();
  for (const file of fileList) {
    formData.append("files", file);
  }

  const banner = $("#upload-banner");
  banner.classList.remove("hidden");
  $("#upload-status-text").textContent = `Uploading ${fileList.length} file(s)...`;

  try {
    const res = await api(`/api/groups/${state.activeGroupId}/photos`, {
      method: "POST",
      body: formData,
    });
    await pollUploadJob(state.activeGroupId, res.job_id);
  } catch (err) {
    banner.classList.add("hidden");
    showToast(err.message);
  } finally {
    $("#file-upload-input").value = "";
  }
}

function bindEvents() {
  // Auth tabs
  $$("[data-auth-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.authTab;
      $$("[data-auth-tab]").forEach((b) => {
        b.classList.toggle("active", b === btn);
        b.setAttribute("aria-selected", String(b === btn));
      });
      $("#login-form").classList.toggle("hidden", target !== "login");
      $("#register-form").classList.toggle("hidden", target !== "register");
    });
  });

  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#login-error");
    errEl.classList.add("hidden");
    const fd = new FormData(e.target);
    try {
      const data = await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd)),
      });
      state.token = data.access_token;
      state.user = data.user;
      localStorage.setItem("af_token", state.token);
      await loadGroups();
      renderAuthOrApp();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("#register-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#register-error");
    errEl.classList.add("hidden");
    const fd = new FormData(e.target);
    try {
      const data = await api("/api/auth/register", {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd)),
      });
      state.token = data.access_token;
      state.user = data.user;
      localStorage.setItem("af_token", state.token);
      await loadGroups();
      renderAuthOrApp();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("#btn-logout").addEventListener("click", logout);

  $("#btn-theme-toggle").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    document.documentElement.dataset.theme = next;
    localStorage.setItem("af_theme", next);
  });

  $("#group-select").addEventListener("change", (e) => {
    state.activeGroupId = e.target.value;
    state.activePersonId = null;
    state.activeMoment = null;
    localStorage.setItem("af_group_id", state.activeGroupId);
    renderGroupSelector();
    loadGroupData();
  });

  $("#btn-copy-invite").addEventListener("click", async () => {
    const code = $("#invite-code-label").textContent;
    if (code && code !== "—") {
      await navigator.clipboard?.writeText(code).catch(() => {});
      showToast(`Copied invite code ${code}`);
    }
  });

  $$(".nav-pill").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  $$("[data-jump]").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.jump));
  });

  $("#btn-clear-filter").addEventListener("click", () => {
    state.activePersonId = null;
    state.activeMoment = null;
    state.activeLocation = null;
    state.searchQuery = "";
    $("#search-input").value = "";
    loadGroupData();
  });

  $("#search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    state.searchQuery = $("#search-input").value.trim();
    state.activePersonId = null;
    state.activeMoment = null;
    state.activeLocation = null;
    switchView("featured", false);
    loadGroupData();
  });

  let searchDebounce = null;
  $("#search-input").addEventListener("input", () => {
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(() => {
      state.searchQuery = $("#search-input").value.trim();
      state.activePersonId = null;
      state.activeMoment = null;
      state.activeLocation = null;
      loadGroupData();
    }, 220);
  });

  $("#btn-load-more-featured").addEventListener("click", () => loadGroupData(true));
  $("#btn-load-more-all").addEventListener("click", () => loadGroupData(true));

  $("#btn-slideshow-featured").addEventListener("click", startSlideshow);
  $("#btn-slideshow-filtered").addEventListener("click", startSlideshow);
  $("#btn-slide-prev").addEventListener("click", () => {
    const imgs = state.photos.filter((p) => p.media_type !== "video");
    if (!imgs.length) return;
    state.slideshowIndex = (state.slideshowIndex - 1 + imgs.length) % imgs.length;
    renderSlideFrame(imgs);
  });
  $("#btn-slide-next").addEventListener("click", () => {
    const imgs = state.photos.filter((p) => p.media_type !== "video");
    if (!imgs.length) return;
    state.slideshowIndex = (state.slideshowIndex + 1) % imgs.length;
    renderSlideFrame(imgs);
  });
  $("#btn-slide-play").addEventListener("click", () => {
    state.slideshowPlaying = !state.slideshowPlaying;
    $("#btn-slide-play").textContent = state.slideshowPlaying ? "Pause" : "Play";
  });
  $("#btn-slide-close").addEventListener("click", () => $("#slideshow-dialog").close());
  $("#slideshow-dialog").addEventListener("close", () => clearInterval(state.slideshowTimer));

  $("#btn-fav-photo").addEventListener("click", async () => {
    if (!state.lightboxPhoto) return;
    try {
      const res = await api(`/api/groups/${state.activeGroupId}/photos/${state.lightboxPhoto.id}/favorite`, {
        method: "POST",
      });
      state.lightboxPhoto.is_favorite = res.is_favorite;
      $("#btn-fav-photo").textContent = res.is_favorite ? "♥ Favorited" : "♡ Favorite";
      await loadGroupData();
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#comment-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.lightboxPhoto) return;
    const fd = new FormData(e.target);
    const body = String(fd.get("body") || "").trim();
    if (!body) return;
    try {
      await api(`/api/groups/${state.activeGroupId}/photos/${state.lightboxPhoto.id}/comments`, {
        method: "POST",
        body: JSON.stringify({ body }),
      });
      e.target.reset();
      await loadComments(state.lightboxPhoto.id);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#btn-run-backup").addEventListener("click", async () => {
    try {
      const res = await api(`/api/groups/${state.activeGroupId}/backup`, { method: "POST" });
      await loadStorageHealth();
      showToast(`Backup created: ${res.backup.filename}`);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#btn-rename-active-person").addEventListener("click", () => {
    const person = state.people.find((p) => p.id === state.activePersonId);
    if (person) openRenameDialog(person);
  });

  // Photo filter chips
  $$("#photo-filter-chips .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      $$("#photo-filter-chips .chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      state.activePersonId = null;
      state.activeMoment = chip.dataset.moment || null;
      loadGroupData();
    });
  });

  // File upload + drag & drop
  $("#file-upload-input").addEventListener("change", (e) => handleFileUpload(e.target.files));
  const dropZone = $("#drop-zone");
  dropZone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropZone.classList.add("drag-over");
  });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("drag-over"));
  dropZone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropZone.classList.remove("drag-over");
    if (!hasMinRole("contributor")) {
      showToast("Viewers cannot upload photos to this group.");
      return;
    }
    handleFileUpload(e.dataTransfer.files);
  });

  $("#add-member-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#add-member-error");
    errEl.classList.add("hidden");
    const fd = new FormData(e.target);
    try {
      await api(`/api/groups/${state.activeGroupId}/members`, {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd)),
      });
      e.target.reset();
      await loadMembers();
      showToast("Member added to group");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("#create-invite-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await api(`/api/groups/${state.activeGroupId}/invites`, {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd)),
      });
      e.target.reset();
      await navigator.clipboard?.writeText(res.invite.code).catch(() => {});
      await loadInvites();
      showToast(`Generated & copied ${res.invite.code} (${res.invite.role})`);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#import-folder-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await api(`/api/groups/${state.activeGroupId}/import`, {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd)),
      });
      e.target.reset();
      await pollUploadJob(state.activeGroupId, res.job_id);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#btn-delete-group").addEventListener("click", async () => {
    const g = activeGroup();
    if (!g) return;
    try {
      await api(`/api/groups/${g.id}`, { method: "DELETE" });
      state.activeGroupId = "";
      await loadGroups();
      switchView("featured");
      showToast(`Deleted group "${g.name}"`);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#btn-rescan-faces").addEventListener("click", async () => {
    try {
      const res = await api(`/api/groups/${state.activeGroupId}/people/rescan`, {
        method: "POST",
      });
      await loadGroupData();
      showToast(`Re-scanned group faces: ${res.people_count} person album(s)`);
    } catch (err) {
      showToast(err.message);
    }
  });

  // Dialog close buttons & light dismiss
  $$("[data-close-dialog]").forEach((btn) => {
    btn.addEventListener("click", () => $(`#${btn.dataset.closeDialog}`).close());
  });
  $$("dialog").forEach((dlg) => {
    dlg.addEventListener("click", (e) => {
      if (e.target === dlg) dlg.close();
    });
  });

  $("#btn-new-group").addEventListener("click", async () => {
    const driveSel = $("#create-group-drive-select");
    driveSel.innerHTML = `<option value="Default">Default</option>`;
    try {
      const res = await api("/api/groups/drives");
      driveSel.innerHTML = "";
      for (const d of res.drives || []) {
        driveSel.add(new Option(`${d.name} (${d.free_gb} GB free / ${d.total_gb} GB)`, d.name));
      }
    } catch {
      // Fallback to Default option
    }
    $("#create-group-dialog").showModal();
  });
  $("#create-group-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await api("/api/groups", {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd)),
      });
      state.activeGroupId = res.group.id;
      state.activePersonId = null;
      state.activeMoment = null;
      e.target.reset();
      $("#create-group-dialog").close();
      await loadGroups();
      showToast(`Created group "${res.group.name}"`);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#btn-join-group").addEventListener("click", () => {
    $("#join-group-error").classList.add("hidden");
    $("#join-group-dialog").showModal();
  });
  $("#join-group-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#join-group-error");
    errEl.classList.add("hidden");
    const fd = new FormData(e.target);
    try {
      const res = await api("/api/groups/join", {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd)),
      });
      state.activeGroupId = res.group_id;
      state.activePersonId = null;
      state.activeMoment = null;
      e.target.reset();
      $("#join-group-dialog").close();
      await loadGroups();
      showToast(`Joined group "${res.name}"`);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("#rename-person-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const clusterId = fd.get("cluster_id");
    const name = fd.get("name");
    try {
      await api(`/api/groups/${state.activeGroupId}/people/${clusterId}`, {
        method: "PATCH",
        body: JSON.stringify({ name }),
      });
      $("#rename-person-dialog").close();
      await loadGroupData();
      showToast(`Renamed to "${name}"`);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#btn-open-merge").addEventListener("click", () => {
    if (state.people.length < 2) {
      showToast("Need at least 2 detected people in this group to merge.");
      return;
    }
    const srcSel = $("#merge-source-select");
    const dstSel = $("#merge-target-select");
    srcSel.innerHTML = "";
    dstSel.innerHTML = "";
    state.people.forEach((p, idx) => {
      const label = `${p.name} (${p.photo_count} photos)`;
      srcSel.add(new Option(label, p.id, false, idx === 1));
      dstSel.add(new Option(label, p.id, false, idx === 0));
    });
    $("#merge-error").classList.add("hidden");
    $("#merge-people-dialog").showModal();
  });

  $("#merge-people-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#merge-error");
    errEl.classList.add("hidden");
    const fd = new FormData(e.target);
    try {
      const res = await api(`/api/groups/${state.activeGroupId}/people/merge`, {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd)),
      });
      $("#merge-people-dialog").close();
      await loadGroupData();
      showToast(`Merged faces into "${res.name}"`);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  // Lightbox controls
  $("#lightbox-dialog").addEventListener("close", () => {
    const vid = $("#lightbox-video");
    vid.pause();
    vid.removeAttribute("src");
  });
  $("#btn-close-lightbox").addEventListener("click", () => $("#lightbox-dialog").close());
  $("#btn-toggle-boxes").addEventListener("click", () => {
    state.showFaceBoxes = !state.showFaceBoxes;
    $("#btn-toggle-boxes").textContent = state.showFaceBoxes ? "Hide Face Boxes" : "Show Face Boxes";
    renderFaceBoxes();
  });
  $("#btn-edit-photo").addEventListener("click", async () => {
    if (!state.lightboxPhoto) return;
    const nextName = window.prompt("Edit photo title:", state.lightboxPhoto.original_name);
    if (!nextName || !nextName.trim()) return;
    try {
      const res = await api(`/api/groups/${state.activeGroupId}/photos/${state.lightboxPhoto.id}`, {
        method: "PATCH",
        body: JSON.stringify({ original_name: nextName.trim() }),
      });
      state.lightboxPhoto.original_name = res.original_name;
      $("#lightbox-title").textContent = res.original_name;
      await loadGroupData();
      showToast("Photo title updated");
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#btn-delete-photo").addEventListener("click", async () => {
    if (!state.lightboxPhoto) return;
    try {
      await api(`/api/groups/${state.activeGroupId}/photos/${state.lightboxPhoto.id}`, {
        method: "DELETE",
      });
      $("#lightbox-dialog").close();
      await loadGroups();
      showToast("Photo deleted");
    } catch (err) {
      showToast(err.message);
    }
  });
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

bootstrap();
