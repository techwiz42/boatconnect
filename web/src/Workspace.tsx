import { FormEvent, useCallback, useEffect, useState } from "react";
import { api, Balance, Boat, ChecklistRun, ChecklistTemplate, CostEntry, GalleryPhoto, InventoryInput, InventoryItem, LedgerReport, Maintenance, Schedule } from "./api";
import { toUploadJpeg } from "./photo";

type Tab = "gallery" | "inventory" | "checklists" | "maintenance" | "costs" | "ledger";
const TABS: { id: Tab; label: string; membersOnly: boolean; ownersOnly?: boolean }[] = [
  { id: "gallery", label: "Gallery", membersOnly: false },
  { id: "inventory", label: "Inventory", membersOnly: true },
  { id: "checklists", label: "Checklists", membersOnly: true },
  { id: "maintenance", label: "Maintenance", membersOnly: true },
  { id: "costs", label: "Costs", membersOnly: true },
  { id: "ledger", label: "Ledger", membersOnly: true, ownersOnly: true },
];

const money = (cents: number | null): string => (cents === null ? "" : `$${(cents / 100).toFixed(2)}`);
const toCents = (text: string): number | null => {
  const value = Number.parseFloat(text);
  return text.trim() === "" || Number.isNaN(value) ? null : Math.round(value * 100);
};
const today = (): string => new Date().toISOString().slice(0, 10);
const errorText = (e: unknown): string => (e instanceof Error ? e.message : "something went wrong; try again");

/** The boat's working records: the gallery for everyone, the rest for members. Only owners change what is recorded. */
export function Workspace({ boat, isOwner, isMember }: { boat: Boat; isOwner: boolean; isMember: boolean }) {
  const tabs = TABS.filter((t) => (isMember || !t.membersOnly) && (isOwner || !t.ownersOnly));
  const [tab, setTab] = useState<Tab>(isMember ? "inventory" : "gallery");
  return (
    <section className="card workspace">
      <div className="row" role="tablist" aria-label="Boat records">
        {tabs.map((t) => (
          <button key={t.id} type="button" className={tab === t.id ? "button" : "link-button"} aria-selected={tab === t.id} onClick={() => setTab(t.id)}>
            {t.label}
          </button>
        ))}
      </div>
      {tab === "gallery" && <Gallery boatId={boat.id} isOwner={isOwner} />}
      {tab === "inventory" && <Inventory boatId={boat.id} isOwner={isOwner} />}
      {tab === "checklists" && <Checklists boatId={boat.id} isOwner={isOwner} />}
      {tab === "maintenance" && <MaintenanceLog boatId={boat.id} isOwner={isOwner} />}
      {tab === "costs" && <Costs boatId={boat.id} isOwner={isOwner} members={boat.members ?? []} />}
      {tab === "ledger" && isOwner && <LedgerPanel boatId={boat.id} members={boat.members ?? []} />}
    </section>
  );
}

function useLoad<T>(load: () => Promise<T>, deps: unknown[]): { data: T | null; error: string; reload: () => void } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState("");
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let live = true;
    load().then((d) => live && (setData(d), setError(""))).catch((e) => live && setError(errorText(e)));
    return () => {
      live = false;
    };
  }, [...deps, tick]);
  return { data, error, reload: useCallback(() => setTick((t) => t + 1), []) };
}

function Gallery({ boatId, isOwner }: { boatId: string; isOwner: boolean }) {
  const photos = useLoad<GalleryPhoto[]>(() => api.gallery(boatId), [boatId]);
  const [caption, setCaption] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function add(file: File) {
    setBusy(true);
    setError("");
    try {
      await api.uploadGallery(boatId, await toUploadJpeg(file), caption.trim());
      setCaption("");
      photos.reload();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="stack">
      {isOwner && (
        <div className="form">
          <label>
            Caption (optional)
            <input value={caption} maxLength={300} onChange={(e) => setCaption(e.target.value)} />
          </label>
          <label className="file-button">
            Add a photo
            <input type="file" accept="image/*" disabled={busy} onChange={(e) => e.target.files?.[0] && void add(e.target.files[0])} />
          </label>
        </div>
      )}
      {error && <p className="error">{error}</p>}
      {photos.error && <p className="error">{photos.error}</p>}
      {photos.data?.length === 0 && <p className="hint">No photos yet.</p>}
      <div className="gallery">
        {photos.data?.map((p) => (
          <figure key={p.id}>
            <img src={`/api/boats/${boatId}/gallery/${p.id}`} alt={p.caption || "A photo of the boat"} loading="lazy" />
            <figcaption>
              {p.caption}
              {isOwner && (
                <button
                  type="button"
                  className="link-button"
                  onClick={() => void api.removePhoto(boatId, p.id).then(photos.reload, (e) => setError(errorText(e)))}
                >
                  Remove
                </button>
              )}
            </figcaption>
          </figure>
        ))}
      </div>
    </div>
  );
}

const EMPTY_ITEM: InventoryInput = { name: "", category: "", location: "", quantity: 1, condition: "", serial: "", value_cents: null, notes: "" };

function Inventory({ boatId, isOwner }: { boatId: string; isOwner: boolean }) {
  const items = useLoad<InventoryItem[]>(() => api.inventory(boatId), [boatId]);
  const [form, setForm] = useState<{ id: string | null; values: InventoryInput; price: string } | null>(null);
  const [error, setError] = useState("");
  const [linkFor, setLinkFor] = useState<{ itemId: string; label: string; url: string } | null>(null);

  async function save(e: FormEvent) {
    e.preventDefault();
    if (!form) return;
    const body = { ...form.values, value_cents: toCents(form.price) };
    try {
      if (form.id) await api.editInventory(boatId, form.id, body);
      else await api.addInventory(boatId, body);
      setForm(null);
      items.reload();
    } catch (err) {
      setError(errorText(err));
    }
  }

  async function addLink(e: FormEvent) {
    e.preventDefault();
    if (!linkFor) return;
    try {
      await api.addInventoryLink(boatId, linkFor.itemId, linkFor.label, linkFor.url);
      setLinkFor(null);
      items.reload();
    } catch (err) {
      setError(errorText(err));
    }
  }

  const remove = (fn: () => Promise<unknown>) => void fn().then(items.reload, (e) => setError(errorText(e)));

  return (
    <div className="stack">
      {error && <p className="error">{error}</p>}
      {items.error && <p className="error">{items.error}</p>}
      {isOwner && !form && <button type="button" className="button" onClick={() => setForm({ id: null, values: EMPTY_ITEM, price: "" })}>Add an item</button>}
      {form && (
        <form className="form" onSubmit={save}>
          <label>Name<input required maxLength={200} value={form.values.name} onChange={(e) => setForm({ ...form, values: { ...form.values, name: e.target.value } })} /></label>
          <label>Category<input maxLength={60} value={form.values.category} onChange={(e) => setForm({ ...form, values: { ...form.values, category: e.target.value } })} /></label>
          <label>Where it is aboard<input maxLength={120} value={form.values.location} onChange={(e) => setForm({ ...form, values: { ...form.values, location: e.target.value } })} /></label>
          <label>Quantity<input type="number" min={0} value={form.values.quantity} onChange={(e) => setForm({ ...form, values: { ...form.values, quantity: Number(e.target.value) } })} /></label>
          <label>Condition<input maxLength={60} value={form.values.condition} onChange={(e) => setForm({ ...form, values: { ...form.values, condition: e.target.value } })} /></label>
          <label>Serial number<input maxLength={120} value={form.values.serial} onChange={(e) => setForm({ ...form, values: { ...form.values, serial: e.target.value } })} /></label>
          <label>Value (dollars)<input inputMode="decimal" value={form.price} onChange={(e) => setForm({ ...form, price: e.target.value })} /></label>
          <label>Notes<textarea maxLength={1000} value={form.values.notes} onChange={(e) => setForm({ ...form, values: { ...form.values, notes: e.target.value } })} /></label>
          <div className="row"><button type="submit" className="button">Save</button><button type="button" className="link-button" onClick={() => setForm(null)}>Cancel</button></div>
        </form>
      )}
      {items.data?.length === 0 && <p className="hint">Nothing recorded yet.</p>}
      <ul className="list">
        {items.data?.map((item) => (
          <li key={item.id}>
            <strong>{item.name}</strong>
            {item.quantity !== 1 && ` × ${item.quantity}`}
            {item.category && <span className="badge">{item.category}</span>}
            <div className="hint">
              {[item.location, item.condition, item.serial && `serial ${item.serial}`, money(item.value_cents)].filter(Boolean).join(" · ")}
              {item.notes && ` — ${item.notes}`}
            </div>
            {item.links.map((link) => (
              <div key={link.id}>
                <a href={link.url} target="_blank" rel="noopener noreferrer">{link.label || link.url}</a>
                {isOwner && <button type="button" className="link-button" onClick={() => remove(() => api.removeInventoryLink(boatId, item.id, link.id))}>Remove link</button>}
              </div>
            ))}
            {isOwner && (
              <div className="row">
                {linkFor?.itemId === item.id ? (
                  <form className="form" onSubmit={addLink}>
                    <input placeholder="Label, e.g. Engine manual" maxLength={120} value={linkFor.label} onChange={(e) => setLinkFor({ ...linkFor, label: e.target.value })} />
                    <input required placeholder="https://" maxLength={500} value={linkFor.url} onChange={(e) => setLinkFor({ ...linkFor, url: e.target.value })} />
                    <button type="submit" className="button">Add link</button>
                  </form>
                ) : (
                  <button type="button" className="link-button" onClick={() => setLinkFor({ itemId: item.id, label: "", url: "" })}>Add a manual or document link</button>
                )}
                <button type="button" className="link-button" onClick={() => setForm({ id: item.id, values: { name: item.name, category: item.category, location: item.location, quantity: item.quantity, condition: item.condition, serial: item.serial, value_cents: item.value_cents, notes: item.notes }, price: item.value_cents === null ? "" : String(item.value_cents / 100) })}>Edit</button>
                <button type="button" className="link-button" onClick={() => remove(() => api.removeInventory(boatId, item.id))}>Remove</button>
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

function Checklists({ boatId, isOwner }: { boatId: string; isOwner: boolean }) {
  const lists = useLoad<{ templates: ChecklistTemplate[]; runs: ChecklistRun[] }>(() => api.checklists(boatId), [boatId]);
  const [name, setName] = useState("");
  const [lines, setLines] = useState("");
  const [error, setError] = useState("");
  const fail = (e: unknown) => setError(errorText(e));

  async function addTemplate(e: FormEvent) {
    e.preventDefault();
    try {
      await api.addTemplate(boatId, name.trim(), lines.split("\n").map((l) => l.trim()).filter(Boolean));
      setName("");
      setLines("");
      lists.reload();
    } catch (err) {
      fail(err);
    }
  }

  const start = (templateId: string) => void api.startRun(boatId, { template_id: templateId }).then(lists.reload, fail);

  return (
    <div className="stack">
      {error && <p className="error">{error}</p>}
      {lists.error && <p className="error">{lists.error}</p>}
      {isOwner && (
        <form className="form" onSubmit={addTemplate}>
          <label>Template name<input required maxLength={120} placeholder="Pre-departure" value={name} onChange={(e) => setName(e.target.value)} /></label>
          <label>Items, one per line<textarea required rows={5} value={lines} onChange={(e) => setLines(e.target.value)} /></label>
          <button type="submit" className="button">Save template</button>
        </form>
      )}
      <h3>Templates</h3>
      {lists.data?.templates.length === 0 && <p className="hint">No templates yet.</p>}
      <ul className="list">
        {lists.data?.templates.map((t) => (
          <li key={t.id}>
            <strong>{t.name}</strong> <span className="hint">{t.items.length} items</span>
            <div className="row">
              <button type="button" className="link-button" onClick={() => start(t.id)}>Start a run</button>
              {isOwner && <button type="button" className="link-button" onClick={() => void api.removeTemplate(boatId, t.id).then(lists.reload, fail)}>Delete template</button>}
            </div>
          </li>
        ))}
      </ul>
      <h3>Checklists in use</h3>
      {lists.data?.runs.length === 0 && <p className="hint">None started yet.</p>}
      {lists.data?.runs.map((run) => (
        <div key={run.id} className="card">
          <strong>{run.name}</strong>
          <ul className="list">
            {run.items.map((item) => (
              <li key={item.position}>
                <label>
                  <input
                    type="checkbox"
                    checked={item.checked_at !== null}
                    onChange={(e) => void api.tickItem(boatId, run.id, item.position, e.target.checked).then(lists.reload, fail)}
                  />{" "}
                  {item.text}
                </label>
                {item.checked_by_name && <span className="hint"> ticked by {item.checked_by_name}</span>}
              </li>
            ))}
          </ul>
          {isOwner && <button type="button" className="link-button" onClick={() => void api.removeRun(boatId, run.id).then(lists.reload, fail)}>Remove this checklist</button>}
        </div>
      ))}
    </div>
  );
}

function MaintenanceLog({ boatId, isOwner }: { boatId: string; isOwner: boolean }) {
  const record = useLoad<Maintenance>(() => api.maintenance(boatId), [boatId]);
  const [error, setError] = useState("");
  const [hoursDate, setHoursDate] = useState(today());
  const [hours, setHours] = useState("");
  const [entry, setEntry] = useState({ date: today(), description: "", hours: "", cost: "" });
  const [sched, setSched] = useState({ description: "", days: "", hours: "" });
  const [doneFor, setDoneFor] = useState<{ id: string; date: string; hours: string; cost: string } | null>(null);
  const fail = (e: unknown) => setError(errorText(e));

  const submit = (fn: () => Promise<unknown>, after?: () => void) => (e: FormEvent) => {
    e.preventDefault();
    setError("");
    fn().then(() => {
      after?.();
      record.reload();
    }, fail);
  };

  return (
    <div className="stack">
      {error && <p className="error">{error}</p>}
      {record.error && <p className="error">{record.error}</p>}
      {record.data && (
        <p>Engine hours: <strong>{record.data.current_hours ?? "not recorded yet"}</strong></p>
      )}
      {isOwner && (
        <form className="form" onSubmit={submit(() => api.addHours(boatId, hoursDate, Number(hours)), () => setHours(""))}>
          <h3>Record engine hours</h3>
          <label>Date<input type="date" required value={hoursDate} onChange={(e) => setHoursDate(e.target.value)} /></label>
          <label>Engine hours<input required inputMode="decimal" value={hours} onChange={(e) => setHours(e.target.value)} /></label>
          <button type="submit" className="button">Save hours</button>
        </form>
      )}
      <h3>Schedules</h3>
      {record.data?.schedules.length === 0 && <p className="hint">No schedules yet.</p>}
      <ul className="list">
        {record.data?.schedules.map((s: Schedule) => (
          <li key={s.id}>
            <strong>{s.description}</strong>{" "}
            <span className={s.due.status === "ok" ? "badge" : "badge error"}>
              {s.due.status === "ok" ? "on track" : s.due.status === "due_soon" ? "due soon" : "overdue"}
            </span>
            <div className="hint">
              {s.every_days !== null && `every ${s.every_days} days`}
              {s.every_days !== null && s.every_hours !== null && " or "}
              {s.every_hours !== null && `every ${s.every_hours} engine hours`}
              {s.due.next_date && ` · next by ${s.due.next_date}`}
              {s.due.next_hours !== null && ` · next at ${s.due.next_hours} hours`}
            </div>
            {isOwner && doneFor?.id !== s.id && (
              <div className="row">
                <button type="button" className="link-button" onClick={() => setDoneFor({ id: s.id, date: today(), hours: record.data?.current_hours?.toString() ?? "", cost: "" })}>Mark done</button>
                <button type="button" className="link-button" onClick={() => void api.removeSchedule(boatId, s.id).then(record.reload, fail)}>Delete schedule</button>
              </div>
            )}
            {isOwner && doneFor?.id === s.id && (
              <form className="form" onSubmit={submit(() => api.completeSchedule(boatId, s.id, { date: doneFor.date, engine_hours: toHours(doneFor.hours), cost_cents: toCents(doneFor.cost) }), () => setDoneFor(null))}>
                <label>Date done<input type="date" required value={doneFor.date} onChange={(e) => setDoneFor({ ...doneFor, date: e.target.value })} /></label>
                <label>Engine hours<input inputMode="decimal" value={doneFor.hours} onChange={(e) => setDoneFor({ ...doneFor, hours: e.target.value })} /></label>
                <label>Cost (dollars)<input inputMode="decimal" value={doneFor.cost} onChange={(e) => setDoneFor({ ...doneFor, cost: e.target.value })} /></label>
                <div className="row"><button type="submit" className="button">Record</button><button type="button" className="link-button" onClick={() => setDoneFor(null)}>Cancel</button></div>
              </form>
            )}
          </li>
        ))}
      </ul>
      {isOwner && (
        <form className="form" onSubmit={submit(() => api.addSchedule(boatId, { description: sched.description.trim(), every_days: sched.days ? Number(sched.days) : null, every_hours: sched.hours ? Number(sched.hours) : null }), () => setSched({ description: "", days: "", hours: "" }))}>
          <h3>Add a schedule</h3>
          <label>What is serviced<input required maxLength={200} placeholder="Engine oil" value={sched.description} onChange={(e) => setSched({ ...sched, description: e.target.value })} /></label>
          <label>Every (days), optional<input inputMode="numeric" value={sched.days} onChange={(e) => setSched({ ...sched, days: e.target.value })} /></label>
          <label>Every (engine hours), optional<input inputMode="decimal" value={sched.hours} onChange={(e) => setSched({ ...sched, hours: e.target.value })} /></label>
          <button type="submit" className="button">Add schedule</button>
        </form>
      )}
      <h3>Log</h3>
      {record.data?.entries.length === 0 && <p className="hint">Nothing logged yet.</p>}
      <ul className="list">
        {record.data?.entries.map((e) => (
          <li key={e.id}>
            {e.date} — {e.description}
            <div className="hint">
              {[e.engine_hours !== null && `${e.engine_hours} hours`, money(e.cost_cents), `by ${e.created_by_name}`].filter(Boolean).join(" · ")}
            </div>
          </li>
        ))}
      </ul>
      {isOwner && (
        <form className="form" onSubmit={submit(() => api.addMaintenance(boatId, { date: entry.date, description: entry.description.trim(), engine_hours: toHours(entry.hours), cost_cents: toCents(entry.cost) }), () => setEntry({ date: today(), description: "", hours: "", cost: "" }))}>
          <h3>Log a job</h3>
          <label>Date<input type="date" required value={entry.date} onChange={(e) => setEntry({ ...entry, date: e.target.value })} /></label>
          <label>What was done<input required maxLength={500} value={entry.description} onChange={(e) => setEntry({ ...entry, description: e.target.value })} /></label>
          <label>Engine hours, optional<input inputMode="decimal" value={entry.hours} onChange={(e) => setEntry({ ...entry, hours: e.target.value })} /></label>
          <label>Cost (dollars), optional<input inputMode="decimal" value={entry.cost} onChange={(e) => setEntry({ ...entry, cost: e.target.value })} /></label>
          <button type="submit" className="button">Log it</button>
        </form>
      )}
    </div>
  );
}

const toHours = (text: string): number | null => {
  const value = Number.parseFloat(text);
  return text.trim() === "" || Number.isNaN(value) ? null : value;
};

function LedgerPanel({ boatId, members }: { boatId: string; members: { user_id: string; name: string; role: string }[] }) {
  const owners = members.filter((m) => m.role === "owner");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [report, setReport] = useState<LedgerReport | null>(null);
  const [error, setError] = useState("");
  const [settle, setSettle] = useState({ date: today(), memo: "", amount: "", from_user: owners[0]?.user_id ?? "", to_user: owners[1]?.user_id ?? owners[0]?.user_id ?? "" });
  const [notice, setNotice] = useState("");
  const [companyLabel, setCompanyLabel] = useState("");

  async function reverse(sourceId: string) {
    const reason = window.prompt("Why is this entry being reversed? The reason is kept with the adjustment.");
    if (!reason || reason.trim().length < 3) {
      if (reason !== null) setError("Give a reason of at least three characters.");
      return;
    }
    setError("");
    setNotice("");
    try {
      await api.reverseEntry(boatId, sourceId, reason.trim());
      setNotice("Entry reversed. The original stays in the journal.");
      await load();
    } catch (err) {
      setError(errorText(err));
    }
  }
  const [boatValue, setBoatValue] = useState({ date: today(), memo: "", amount: "", member: owners[0]?.user_id ?? "" });

  async function recordBoatValue(e: FormEvent) {
    e.preventDefault();
    setError("");
    setNotice("");
    try {
      await api.addBoatValue(boatId, { date: boatValue.date, memo: boatValue.memo.trim(), amount_cents: toCents(boatValue.amount) ?? 0, member: boatValue.member });
      setBoatValue({ ...boatValue, memo: "", amount: "" });
      setNotice("Boat value recorded.");
      await load();
    } catch (err) {
      setError(errorText(err));
    }
  }
  const [payment, setPayment] = useState({ date: today(), memo: "", amount: "", member: owners[0]?.user_id ?? "" });

  async function saveCompanyAccount(e: FormEvent) {
    e.preventDefault();
    setError("");
    try {
      await api.setCompanyAccount(boatId, companyLabel.trim());
      setCompanyLabel("");
      setNotice("Company account saved.");
      await load();
    } catch (err) {
      setError(errorText(err));
    }
  }

  async function recordPayment(e: FormEvent) {
    e.preventDefault();
    setError("");
    setNotice("");
    try {
      await api.addContribution(boatId, { date: payment.date, memo: payment.memo.trim(), amount_cents: toCents(payment.amount) ?? 0, member: payment.member });
      setPayment({ ...payment, memo: "", amount: "" });
      setNotice("Payment into the company recorded.");
      await load();
    } catch (err) {
      setError(errorText(err));
    }
  }

  async function load(e?: FormEvent) {
    e?.preventDefault();
    setError("");
    try {
      setReport(await api.ledger(boatId, start, end));
    } catch (err) {
      setError(errorText(err));
    }
  }

  async function record(e: FormEvent) {
    e.preventDefault();
    setError("");
    setNotice("");
    try {
      await api.addSettlement(boatId, { date: settle.date, memo: settle.memo.trim(), amount_cents: toCents(settle.amount) ?? 0, from_user: settle.from_user, to_user: settle.to_user });
      setSettle({ ...settle, memo: "", amount: "" });
      setNotice("Settlement recorded.");
      await load();
    } catch (err) {
      setError(errorText(err));
    }
  }

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [boatId]);

  return (
    <div className="stack">
      <h3>Ledger</h3>
      {report && (
        <>
          <h4>Balance check</h4>
          <p>
            Bank account and boat: <strong>{money(report.bank_balance_cents + report.boat_value_cents)}</strong>.
            Owners' capital: <strong>{money(report.check.capital_cents)}</strong>.{" "}
            {report.check.balanced ? <span>Balanced.</span> : <span className="error">Not balanced: check the entries.</span>}
          </p>
          <ul className="list">
            <li>Boat: <strong>{money(report.boat_value_cents)}</strong></li>
            <li>{report.company_account ? `Company bank account (${report.company_account})` : "Company bank account"}: <strong>{money(report.bank_balance_cents)}</strong></li>
          </ul>
        </>
      )}
      <h4>Company bank account</h4>
      {report?.company_account ? null : (
        <p className="hint">Not set up yet. Enter the account name with its last four digits only.</p>
      )}
      <form className="form" onSubmit={saveCompanyAccount}>
        <label>Account name, last four digits
          <input required maxLength={120} placeholder="SV Scooter, LLC operating - ending 1234" value={companyLabel} onChange={(e) => setCompanyLabel(e.target.value)} />
        </label>
        <button type="submit" className="button">Save company account</button>
      </form>
      <form className="form" onSubmit={load}>
        <label>From<input type="date" value={start} onChange={(e) => setStart(e.target.value)} /></label>
        <label>To<input type="date" value={end} onChange={(e) => setEnd(e.target.value)} /></label>
        <button type="submit" className="button">Show</button>
        <a href={api.ledgerCsvUrl(boatId, start, end)}>Download CSV</a>
      </form>
      {error && <p className="error">{error}</p>}
      {report && (
        <>
          <h4>Spending{report.start || report.end ? " in this period" : ""}</h4>
          <ul className="list">
            {report.accounts.map((a) => <li key={a.account}>{a.name}: <strong>{money(a.balance_cents)}</strong></li>)}
            {report.accounts.length === 0 && <li className="hint">Nothing posted in this period.</li>}
          </ul>
          <h4>Owners' capital, as of {report.end ?? "today"}</h4>
          <ul className="list">
            {report.capital.map((c) => (
              <li key={c.user_id}>
                {c.name}: <strong>{money(c.balance_cents)}</strong>
                <span className="hint"> {c.balance_cents === 0 ? "· nothing posted yet" : c.balance_cents > 0 ? "· the company owes this capital" : "· carries more than paid in"}</span>
              </li>
            ))}
          </ul>
          <h4>Journal</h4>
          <ul className="list">
            {report.journal.map((j) => (
              <li key={`${j.source_id}-${j.lines[0]?.account}-${j.date}-${j.lines[0]?.debit_cents}`}>
                {j.adjusts && <strong className="error"> ADJUSTMENT </strong>}
                {j.date} — {j.memo || (j.kind === "settlement" ? "Settlement" : "Cost")}
                <div className="hint">
                  {j.posted_by ? `Posted by ${j.posted_by}${j.posted_at ? ` on ${new Date(j.posted_at * 1000).toLocaleDateString()}` : ""}` : "Posted before tracking of who posted each entry"}
                </div>
                {j.reversal && (
                  <div className="error">
                    Reversed by {j.reversal.reversed_by ?? "someone"}{j.reversal.reversed_at ? ` on ${new Date(j.reversal.reversed_at * 1000).toLocaleDateString()}` : ""}: {j.reversal.reason}
                  </div>
                )}
                {!j.adjusts && !j.reversal && (
                  <button type="button" className="link-button" onClick={() => void reverse(j.source_id)}>Reverse this entry</button>
                )}
                {j.lines.map((l) => (
                  <div key={`${l.account}-${l.debit_cents}-${l.credit_cents}`} className="hint">
                    {l.account} {l.debit_cents > 0 ? `debit ${money(l.debit_cents)}` : `credit ${money(l.credit_cents)}`}
                  </div>
                ))}
              </li>
            ))}
          </ul>
        </>
      )}
      <form className="form" onSubmit={recordBoatValue}>
        <h4>Record the boat's value</h4>
        <p className="hint">The boat the company holds, as contributed by an owner. It adds to that owner's capital.</p>
        <label>Date<input type="date" required value={boatValue.date} onChange={(e) => setBoatValue({ ...boatValue, date: e.target.value })} /></label>
        <label>Note<input maxLength={200} value={boatValue.memo} onChange={(e) => setBoatValue({ ...boatValue, memo: e.target.value })} /></label>
        <label>Value (dollars)<input required inputMode="decimal" value={boatValue.amount} onChange={(e) => setBoatValue({ ...boatValue, amount: e.target.value })} /></label>
        <label>Contributed by
          <select value={boatValue.member} onChange={(e) => setBoatValue({ ...boatValue, member: e.target.value })}>
            {owners.map((m) => <option key={m.user_id} value={m.user_id}>{m.name}</option>)}
          </select>
        </label>
        <button type="submit" className="button">Record boat value</button>
      </form>
      <form className="form" onSubmit={recordPayment}>
        <h4>Record a payment into the company</h4>
        <p className="hint">An owner's dues or other payment into the company account. It adds to that owner's capital.</p>
        <label>Date<input type="date" required value={payment.date} onChange={(e) => setPayment({ ...payment, date: e.target.value })} /></label>
        <label>Note<input maxLength={200} value={payment.memo} onChange={(e) => setPayment({ ...payment, memo: e.target.value })} /></label>
        <label>Amount (dollars)<input required inputMode="decimal" value={payment.amount} onChange={(e) => setPayment({ ...payment, amount: e.target.value })} /></label>
        <label>Owner
          <select value={payment.member} onChange={(e) => setPayment({ ...payment, member: e.target.value })}>
            {owners.map((m) => <option key={m.user_id} value={m.user_id}>{m.name}</option>)}
          </select>
        </label>
        <button type="submit" className="button">Record payment</button>
      </form>
      <form className="form" onSubmit={record}>
        <h4>Record a settlement</h4>
        <p className="hint">One owner pays another. Use it when money changes hands to square up.</p>
        <label>Date<input type="date" required value={settle.date} onChange={(e) => setSettle({ ...settle, date: e.target.value })} /></label>
        <label>Note<input maxLength={200} value={settle.memo} onChange={(e) => setSettle({ ...settle, memo: e.target.value })} /></label>
        <label>Amount (dollars)<input required inputMode="decimal" value={settle.amount} onChange={(e) => setSettle({ ...settle, amount: e.target.value })} /></label>
        <label>From
          <select value={settle.from_user} onChange={(e) => setSettle({ ...settle, from_user: e.target.value })}>
            {owners.map((m) => <option key={m.user_id} value={m.user_id}>{m.name}</option>)}
          </select>
        </label>
        <label>To
          <select value={settle.to_user} onChange={(e) => setSettle({ ...settle, to_user: e.target.value })}>
            {owners.map((m) => <option key={m.user_id} value={m.user_id}>{m.name}</option>)}
          </select>
        </label>
        <button type="submit" className="button">Record settlement</button>
        {notice && <p className="hint">{notice}</p>}
      </form>
    </div>
  );
}

const COMPANY = "__company__";

function Costs({ boatId, isOwner, members }: { boatId: string; isOwner: boolean; members: { user_id: string; name: string; role: string }[] }) {
  const data = useLoad<{ costs: CostEntry[]; balances: Balance[]; company_account: string | null }>(() => api.costs(boatId), [boatId]);
  const owners = members.filter((m) => m.role === "owner");
  const [error, setError] = useState("");
  const [form, setForm] = useState({ date: today(), description: "", category: "", amount: "", paid_by: owners[0]?.user_id ?? "" });

  async function add(e: FormEvent) {
    e.preventDefault();
    setError("");
    try {
      const payer = form.paid_by === COMPANY ? { paid_by_company: true } : { paid_by: form.paid_by };
      await api.addCost(boatId, { date: form.date, description: form.description.trim(), category: form.category.trim(), amount_cents: toCents(form.amount) ?? 0, ...payer });
      setForm({ ...form, description: "", category: "", amount: "" });
      data.reload();
    } catch (err) {
      setError(errorText(err));
    }
  }

  return (
    <div className="stack">
      <p className="hint">Each cost is shared among the owners in proportion to their shares. Crew do not share costs.</p>
      {error && <p className="error">{error}</p>}
      {data.error && <p className="error">{data.error}</p>}
      {data.data && (
        <>
          <h3>Who owes whom</h3>
          {data.data.balances.length === 0 && <p className="hint">Everyone is square.</p>}
          <ul className="list">
            {data.data.balances.map((b) => (
              <li key={b.user_id}>{b.name}: {b.balance_cents > 0 ? `is owed ${money(b.balance_cents)}` : `owes ${money(-b.balance_cents)}`}</li>
            ))}
          </ul>
          <h3>Costs</h3>
          {data.data.costs.length === 0 && <p className="hint">No costs yet.</p>}
          <ul className="list">
            {data.data.costs.map((c) => (
              <li key={c.id}>
                {c.date} — {c.description} <strong>{money(c.amount_cents)}</strong>
                <div className="hint">paid by {c.paid_by_name}{c.category && ` · ${c.category}`}</div>
                {isOwner && <button type="button" className="link-button" onClick={() => void api.removeCost(boatId, c.id).then(data.reload, (e) => setError(errorText(e)))}>Remove</button>}
              </li>
            ))}
          </ul>
        </>
      )}
      {isOwner && owners.length > 0 && (
        <form className="form" onSubmit={add}>
          <h3>Add a cost</h3>
          <label>Date<input type="date" required value={form.date} onChange={(e) => setForm({ ...form, date: e.target.value })} /></label>
          <label>What for<input required maxLength={200} value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} /></label>
          <label>Category<input maxLength={60} placeholder="Fuel, berth, repairs" value={form.category} onChange={(e) => setForm({ ...form, category: e.target.value })} /></label>
          <label>Amount (dollars)<input required inputMode="decimal" value={form.amount} onChange={(e) => setForm({ ...form, amount: e.target.value })} /></label>
          <label>Paid by
            <select value={form.paid_by} onChange={(e) => setForm({ ...form, paid_by: e.target.value })}>
              {members.filter((m) => m.role === "owner").map((m) => <option key={m.user_id} value={m.user_id}>{m.name}</option>)}
              {data.data?.company_account && <option value={COMPANY}>Company account ({data.data.company_account})</option>}
            </select>
          </label>
          <button type="submit" className="button">Add cost</button>
        </form>
      )}
    </div>
  );
}
