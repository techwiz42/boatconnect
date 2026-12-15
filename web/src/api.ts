// The server's API. Every call is to the same origin, with the login cookie; a refused request comes back as an ApiError whose message is fit to show.

export interface Me {
  id: string;
  email: string;
  name: string;
  phone: string; // empty for someone registered before telephone numbers were kept: Your account asks them for it
  is_admin: boolean;
  email_trips: boolean; // whether they want an email when a trip on one of their boats is booked, changed or cancelled
}

export type Role = "owner" | "crew";

export interface Member {
  user_id: string;
  name: string;
  phone: string;
  role: Role;
  share_percent: number | null;
}

export interface MyRequest {
  id: string;
  role: Role;
  share_percent: number | null;
}

export interface ShareChange {
  user_id: string;
  name: string;
  old_share: number | null; // null: they joined as an owner with new_share
  new_share: number | null; // null: they left the boat
  created_at: number;
}

export interface BoatPhoto {
  version: number; // changes whenever the photo does, so a browser fetches the new one
}

export interface Boat {
  id: string;
  name: string;
  home_port: string;
  description: string;
  timezone: string;
  legal_owner: string;
  status: "pending" | "approved" | "rejected";
  owner_count: number;
  crew_count: number;
  photo: BoatPhoto | null;
  unallocated_percent: number; // the part of the boat no owner holds yet: room for a new owner
  my_role: Role | null;
  my_request: MyRequest | null;
  members?: Member[];
  share_history?: ShareChange[];
}

export interface Aboard {
  user_id: string;
  name: string;
}

export interface Trip {
  id: string;
  title: string;
  start: number;
  end: number;
  capacity: number | null;
  notes: string;
  created_by: string;
  created_by_name: string;
  aboard: Aboard[];
  i_am_aboard: boolean;
  can_edit: boolean;
}

export interface TripInput {
  title: string;
  start: number;
  end: number;
  capacity: number | null;
  notes: string;
}

export interface JoinRequest {
  id: string;
  boat_id: string;
  boat_name: string;
  user_id: string;
  user_name: string;
  role: Role;
  share_percent: number | null;
  message: string;
  created_at: number;
}

export interface PendingBoat {
  id: string;
  name: string;
  home_port: string;
  description: string;
  timezone: string;
}

export interface Inbox {
  boats: PendingBoat[];
  requests: JoinRequest[];
}

export interface Person {
  id: string;
  email: string;
  name: string;
  phone: string;
  created_at: number;
  last_login_at: number | null;
  boats: number; // how many boats they belong to
}

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

/** What to tell the user about an error answer: the server's sentence, or for a form that was filled in wrongly the first thing that is wrong with it. */
export function messageOf(body: unknown, status: number): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail.length) {
    const first = detail[0] as { msg?: string; loc?: unknown[] };
    const field = Array.isArray(first.loc) ? String(first.loc[first.loc.length - 1] ?? "") : "";
    const text = String(first.msg ?? "that is not valid").replace(/^Value error, /, "");
    return field && !text.toLowerCase().includes(field.replace(/_/g, " ")) ? `${field.replace(/_/g, " ")}: ${text}` : text;
  }
  return status >= 500 ? "something went wrong on our side; please try again" : "that request was refused";
}

async function call<T>(method: string, path: string, body?: unknown, raw?: Blob): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      credentials: "same-origin",
      headers: raw ? { "Content-Type": raw.type || "application/octet-stream" } : body === undefined ? undefined : { "Content-Type": "application/json" },
      body: raw ?? (body === undefined ? undefined : JSON.stringify(body)),
    });
  } catch {
    throw new ApiError(0, "could not reach the server; check your connection");
  }
  const text = await response.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null;
  }
  if (!response.ok) throw new ApiError(response.status, messageOf(data, response.status));
  return data as T;
}

export interface InventoryLink {
  id: string;
  label: string;
  url: string;
}

export interface InventoryInput {
  name: string;
  category: string;
  location: string;
  quantity: number;
  condition: string;
  serial: string;
  value_cents: number | null;
  notes: string;
}

export interface InventoryItem extends InventoryInput {
  id: string;
  updated_by_name: string;
  updated_at: number;
  links: InventoryLink[];
}

export interface ChecklistTemplate {
  id: string;
  name: string;
  items: string[];
}

export interface ChecklistRun {
  id: string;
  name: string;
  booking_title: string | null;
  items: { position: number; text: string; checked_at: number | null; checked_by_name: string | null }[];
}

export interface Due {
  status: "ok" | "due_soon" | "overdue";
  next_date: string | null;
  next_hours: number | null;
  remaining_days: number | null;
  remaining_hours: number | null;
}

export interface Schedule {
  id: string;
  description: string;
  every_days: number | null;
  every_hours: number | null;
  last_done_date: string | null;
  last_done_hours: number | null;
  base_date: string;
  base_hours: number;
  due: Due;
}

export interface MaintenanceEntry {
  id: string;
  date: string;
  engine_hours: number | null;
  description: string;
  cost_cents: number | null;
  created_by_name: string;
}

export interface Maintenance {
  readings: { id: string; date: string; hours: number }[];
  entries: MaintenanceEntry[];
  schedules: Schedule[];
  current_hours: number | null;
  today: string;
}

export interface CostEntry {
  id: string;
  date: string;
  description: string;
  category: string;
  amount_cents: number;
  paid_by: string | null;
  paid_by_company: number;
  paid_by_name: string;
}

export interface LedgerAccount {
  account: string;
  name: string;
  kind: "expense" | "allocation" | "bank";
  balance_cents: number;
}

export interface JournalEntry {
  date: string;
  source_id: string;
  kind: "cost" | "settlement" | "contribution";
  memo: string;
  posted_by: string | null;
  posted_at: number | null;
  adjusts: string | null;
  reversal?: { reversed_by: string | null; reversed_at: number | null; reason: string };
  lines: { account: string; debit_cents: number; credit_cents: number }[];
}

export interface LedgerReport {
  start: string | null;
  end: string | null;
  accounts: LedgerAccount[];
  capital: Balance[];
  journal: JournalEntry[];
  company_account: string | null;
  bank_balance_cents: number;
  boat_value_cents: number;
  check: { assets_cents: number; capital_cents: number; balanced: boolean };
}

export interface Balance {
  user_id: string;
  name: string;
  balance_cents: number;
}

export interface GalleryPhoto {
  id: string;
  caption: string;
  created_at: number;
}

export const api = {
  me: () => call<Me>("GET", "/api/auth/me"),
  register: (email: string, name: string, phone: string, password: string) => call<Me>("POST", "/api/auth/register", { email, name, phone, password }),
  login: (email: string, password: string) => call<Me>("POST", "/api/auth/login", { email, password }),
  logout: () => call<{ ok: boolean }>("POST", "/api/auth/logout"),
  forgot: (email: string) => call<{ ok: boolean }>("POST", "/api/auth/forgot", { email }),
  reset: (token: string, password: string) => call<{ ok: boolean }>("POST", "/api/auth/reset", { token, password }),
  unsubscribe: (token: string) => call<{ ok: boolean }>("POST", `/api/unsubscribe/${encodeURIComponent(token)}`),
  setPreferences: (emailTrips: boolean) => call<Me>("PATCH", "/api/auth/preferences", { email_trips: emailTrips }),
  setProfile: (name: string, phone: string) => call<Me>("PATCH", "/api/auth/profile", { name, phone }),
  changePassword: (current: string, password: string) => call<{ ok: boolean }>("POST", "/api/auth/password", { current, password }),
  deleteAccount: (password: string) => call<{ ok: boolean }>("POST", "/api/auth/delete-account", { password }),
  people: () => call<Person[]>("GET", "/api/admin/users"),
  editPerson: (id: string, p: { name: string; email: string; phone: string }) => call<{ ok: boolean }>("PATCH", `/api/admin/users/${id}`, p),
  deletePerson: (id: string) => call<{ ok: boolean }>("DELETE", `/api/admin/users/${id}`),
  messageCrew: (boatId: string, subject: string, body: string) => call<{ sent: number }>("POST", `/api/boats/${boatId}/messages`, { subject, body }),
  inventory: (boatId: string) => call<InventoryItem[]>("GET", `/api/boats/${boatId}/inventory`),
  addInventory: (boatId: string, item: InventoryInput) => call<{ id: string }>("POST", `/api/boats/${boatId}/inventory`, item),
  editInventory: (boatId: string, itemId: string, item: InventoryInput) => call<{ ok: boolean }>("PUT", `/api/boats/${boatId}/inventory/${itemId}`, item),
  removeInventory: (boatId: string, itemId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/inventory/${itemId}`),
  addInventoryLink: (boatId: string, itemId: string, label: string, url: string) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/inventory/${itemId}/links`, { label, url }),
  removeInventoryLink: (boatId: string, itemId: string, linkId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/inventory/${itemId}/links/${linkId}`),
  checklists: (boatId: string) => call<{ templates: ChecklistTemplate[]; runs: ChecklistRun[] }>("GET", `/api/boats/${boatId}/checklists`),
  addTemplate: (boatId: string, name: string, items: string[]) => call<{ id: string }>("POST", `/api/boats/${boatId}/checklists/templates`, { name, items }),
  removeTemplate: (boatId: string, templateId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/checklists/templates/${templateId}`),
  startRun: (boatId: string, body: { name?: string; items?: string[]; template_id?: string }) => call<{ id: string }>("POST", `/api/boats/${boatId}/checklists/runs`, body),
  tickItem: (boatId: string, runId: string, position: number, checked: boolean) =>
    call<{ ok: boolean }>("PUT", `/api/boats/${boatId}/checklists/runs/${runId}/items/${position}`, { checked }),
  removeRun: (boatId: string, runId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/checklists/runs/${runId}`),
  maintenance: (boatId: string) => call<Maintenance>("GET", `/api/boats/${boatId}/maintenance`),
  addHours: (boatId: string, date: string, hours: number) => call<{ ok: boolean }>("POST", `/api/boats/${boatId}/maintenance/hours`, { date, hours }),
  addMaintenance: (boatId: string, e: { date: string; description: string; engine_hours: number | null; cost_cents: number | null }) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/maintenance/entries`, e),
  addSchedule: (boatId: string, s: { description: string; every_days: number | null; every_hours: number | null }) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/maintenance/schedules`, s),
  removeSchedule: (boatId: string, scheduleId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/maintenance/schedules/${scheduleId}`),
  completeSchedule: (boatId: string, scheduleId: string, d: { date: string; engine_hours: number | null; cost_cents: number | null }) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/maintenance/schedules/${scheduleId}/done`, d),
  gallery: (boatId: string) => call<GalleryPhoto[]>("GET", `/api/boats/${boatId}/gallery`),
  uploadGallery: (boatId: string, picture: Blob, caption: string) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/gallery?caption=${encodeURIComponent(caption)}`, undefined, picture),
  editCaption: (boatId: string, photoId: string, caption: string) => call<{ ok: boolean }>("PUT", `/api/boats/${boatId}/gallery/${photoId}`, { caption }),
  removePhoto: (boatId: string, photoId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/gallery/${photoId}`),
  costs: (boatId: string) => call<{ costs: CostEntry[]; balances: Balance[]; company_account: string | null }>("GET", `/api/boats/${boatId}/costs`),
  setCompanyAccount: (boatId: string, label: string) => call<{ ok: boolean }>("PUT", `/api/boats/${boatId}/company-account`, { label }),
  reverseEntry: (boatId: string, sourceId: string, reason: string) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/ledger/${sourceId}/reverse`, { reason }),
  addBoatValue: (boatId: string, c: { date: string; memo: string; amount_cents: number; member: string }) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/boat-value`, c),
  addContribution: (boatId: string, c: { date: string; memo: string; amount_cents: number; member: string }) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/contributions`, c),
  addCost: (boatId: string, c: { date: string; description: string; category: string; amount_cents: number; paid_by?: string; paid_by_company?: boolean }) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/costs`, c),
  removeCost: (boatId: string, costId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/costs/${costId}`),
  ledger: (boatId: string, start: string, end: string) => {
    const query = new URLSearchParams();
    if (start) query.set("start", start);
    if (end) query.set("end", end);
    const qs = query.toString();
    return call<LedgerReport>("GET", `/api/boats/${boatId}/ledger${qs ? `?${qs}` : ""}`);
  },
  ledgerCsvUrl: (boatId: string, start: string, end: string) => {
    const query = new URLSearchParams();
    if (start) query.set("start", start);
    if (end) query.set("end", end);
    const qs = query.toString();
    return `/api/boats/${boatId}/ledger.csv${qs ? `?${qs}` : ""}`;
  },
  addSettlement: (boatId: string, s: { date: string; memo: string; amount_cents: number; from_user: string; to_user: string }) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/settlements`, s),
  deleteBoat: (boatId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}`),
  boats: () => call<Boat[]>("GET", "/api/boats"),
  boat: (id: string) => call<Boat>("GET", `/api/boats/${id}`),
  addBoat: (b: { name: string; home_port: string; description: string; timezone: string; share_percent: number; legal_owner?: string }) => call<{ id: string }>("POST", "/api/boats", b),
  editBoat: (boatId: string, b: { name: string; home_port: string; description: string; timezone: string; legal_owner: string }) => call<{ ok: boolean }>("PATCH", `/api/boats/${boatId}`, b),
  join: (boatId: string, role: Role, sharePercent: number | null, message: string) =>
    call<{ id: string }>("POST", `/api/boats/${boatId}/join-requests`, { role, share_percent: sharePercent, message }),
  setShare: (boatId: string, sharePercent: number) => call<{ ok: boolean }>("PATCH", `/api/boats/${boatId}/my-share`, { share_percent: sharePercent }),
  calendarFeed: () => call<{ path: string }>("GET", "/api/calendar-feed"),
  resetCalendarFeed: () => call<{ path: string }>("POST", "/api/calendar-feed/reset"),
  uploadPhoto: (boatId: string, picture: Blob) => call<BoatPhoto>("PUT", `/api/boats/${boatId}/photo`, undefined, picture),
  deletePhoto: (boatId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/photo`),
  removeMember: (boatId: string, userId: string) => call<{ ok: boolean }>("DELETE", `/api/boats/${boatId}/members/${userId}`),
  inbox: () => call<Inbox>("GET", "/api/inbox"),
  decideBoat: (boatId: string, approve: boolean) => call<{ ok: boolean }>("POST", `/api/boats/${boatId}/decision`, { approve }),
  decideRequest: (requestId: string, approve: boolean) => call<{ ok: boolean }>("POST", `/api/join-requests/${requestId}/decision`, { approve }),
  trips: (boatId: string, start: number, end: number) => call<Trip[]>("GET", `/api/boats/${boatId}/bookings?start=${start}&end=${end}`),
  addTrip: (boatId: string, t: TripInput) => call<{ id: string }>("POST", `/api/boats/${boatId}/bookings`, t),
  changeTrip: (tripId: string, t: TripInput) => call<{ ok: boolean }>("PATCH", `/api/bookings/${tripId}`, t),
  cancelTrip: (tripId: string) => call<{ ok: boolean }>("DELETE", `/api/bookings/${tripId}`),
  signOn: (tripId: string) => call<{ ok: boolean }>("POST", `/api/bookings/${tripId}/signon`),
  signOff: (tripId: string, userId: string) => call<{ ok: boolean }>("DELETE", `/api/bookings/${tripId}/signon/${userId}`),
};

/** Where a boat's photo is. The version is in the address so a changed photo is fetched afresh while an unchanged one is kept by the browser. */
export const photoUrl = (boatId: string, photo: BoatPhoto): string => `/api/boats/${boatId}/photo?v=${photo.version}`;
