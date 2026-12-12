import { useEffect, useState } from "react";
import {
  Link,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { CampaignResults } from "./campaign-results";
import { CampaignReports } from "./campaign-reports";
import { CampaignWorkflow } from "./campaign-workflow";
import { CampaignSendControls } from "./campaign-sending";
import { campaignsApi } from "./api/campaigns";
import { gridsApi } from "./api/grids";
import { errorMessage, mediaContentUrl } from "./api/client";
import { PhotoPlanButton, PhotoPlanResult } from "./media";
import {
  submissionStatuses,
  type Audio,
  type Campaign,
  type CampaignInput,
  type Submission,
  type MediaPlan,
} from "./api/types";
import {
  Badge,
  categoryName,
  Confirm,
  date,
  Pager,
  State,
  useLoad,
  publicationLabel,
} from "./shared";

export function CampaignsPage() {
  const [page, setPage] = useState(1);
  const state = useLoad((signal) => campaignsApi.list(page, signal), [page]);
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>Campaigns</h1>
          <p>Черновики и подготовленные кампании.</p>
        </div>
        <Link className="button primary" to="/campaigns/new">
          Создать кампанию
        </Link>
      </div>
      <State {...state} retry={state.reload}>
        <CampaignTable campaigns={state.data ?? []} onChanged={state.reload} />
      </State>
      <Pager
        page={page}
        hasNext={state.data?.length === 25}
        onPage={setPage}
        disabled={state.loading}
      />
    </>
  );
}
/** Preparing, sending or monitoring: stop it first, delete afterwards. */
export function inProgress(c: Campaign) {
  return (
    ["running", "monitoring"].includes(c.status) ||
    (c.preparation_state === "preparing" &&
      ["draft", "ready"].includes(c.status))
  );
}
export function CampaignActions({
  campaign,
  onStopped,
  onDeleted,
}: {
  campaign: Campaign;
  onStopped: () => void;
  onDeleted: () => void;
}) {
  const [confirm, setConfirm] = useState<"stop" | "delete" | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const running = inProgress(campaign);
  async function act() {
    setBusy(true);
    setError("");
    try {
      if (confirm === "stop") {
        await campaignsApi.cancel(campaign.id);
        onStopped();
      } else {
        await campaignsApi.remove(campaign.id);
        onDeleted();
      }
      setConfirm(null);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <button
        className={running ? undefined : "danger"}
        onClick={() => {
          setError("");
          setConfirm(running ? "stop" : "delete");
        }}
      >
        {running ? "Остановить" : "Удалить"}
      </button>
      {error && !confirm && <span role="alert">{error}</span>}
      {confirm && (
        <Confirm
          title={confirm === "stop" ? "Остановить кампанию" : "Удалить кампанию"}
          busy={busy}
          onCancel={() => setConfirm(null)}
          onConfirm={() => void act()}
        >
          {confirm === "stop" ? (
            <p>
              «{campaign.name}» остановится:{" "}
              {campaign.preparation_state === "preparing" &&
              !["running", "monitoring"].includes(campaign.status)
                ? "подбор фото прервётся"
                : "бот перестанет предлагать новые посты, уже отправленные останутся в пабликах"}
              . Продолжить остановленную кампанию нельзя — после остановки её
              можно удалить.
            </p>
          ) : (
            <p>
              «{campaign.name}» пропадёт из списка, отменить это нельзя. Фото
              этой кампании останутся использованными и не появятся в новых
              кампаниях.
            </p>
          )}
          {error && <p role="alert">{error}</p>}
        </Confirm>
      )}
    </>
  );
}
export function CampaignTable({
  campaigns,
  onChanged,
}: {
  campaigns: Campaign[];
  onChanged?: () => void;
}) {
  return campaigns.length ? (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Название</th>
            <th>Сетка</th>
            <th>Status</th>
            <th>Submissions</th>
            <th>Создана</th>
            {onChanged && <th aria-label="Действия" />}
          </tr>
        </thead>
        <tbody>
          {campaigns.map((c) => (
            <tr key={c.id}>
              <td>
                <Link to={`/campaigns/${c.id}`}>{c.name}</Link>
              </td>
              <td>
                <Link to={`/grids/${c.grid_id}`}>{c.grid_name}</Link>
              </td>
              <td>
                <Badge status={c.status} />
              </td>
              <td>{c.submission_count}</td>
              <td>{date(c.created_at)}</td>
              {onChanged && (
                <td>
                  <CampaignActions
                    campaign={c}
                    onStopped={onChanged}
                    onDeleted={onChanged}
                  />
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ) : (
    <div className="empty">
      Кампаний пока нет.{" "}
      <Link to="/campaigns/new">Создать первую кампанию</Link>
    </div>
  );
}
export function CampaignForm({
  initial,
  onSave,
  onCancel,
}: {
  initial?: Campaign;
  onSave: (body: CampaignInput) => Promise<void>;
  onCancel?: () => void;
}) {
  const [params] = useSearchParams();
  const [gridPage, setGridPage] = useState(1);
  const grids = useLoad(
    (signal) => gridsApi.list(gridPage, signal),
    [gridPage],
  );
  const [name, setName] = useState(initial?.name ?? "");
  const [gridId, setGridId] = useState(
    initial?.grid_id ?? params.get("grid") ?? "",
  );
  const selected = useLoad(
    (signal) =>
      gridId ? gridsApi.detail(gridId, signal) : Promise.resolve(undefined),
    [gridId],
  );
  const deletedGrid =
    !initial && selected.data?.id === gridId && !!selected.data.deleted_at;
  const [track, setTrack] = useState(initial?.track_url ?? "");
  const [reviewMode, setReviewMode] = useState<"AUTO" | "REVIEW_BEFORE_SEND">(
    initial?.photo_review_mode ?? "AUTO",
  );
  const [caption, setCaption] = useState(initial?.caption ?? "");
  const [hours, setHours] = useState(
    String(initial?.publication_check_hours ?? 72),
  );
  const [audio, setAudio] = useState<Audio>();
  const [trackError, setTrackError] = useState("");
  const [parsing, setParsing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    setAudio(undefined);
    setTrackError("");
    if (!track.trim()) {
      setParsing(false);
      return;
    }
    const controller = new AbortController();
    setParsing(true);
    const timer = setTimeout(() => {
      campaignsApi
        .parseTrack(track, controller.signal)
        .then((result) => {
          if (!controller.signal.aborted) setAudio(result);
        })
        .catch((err: unknown) => {
          if (!controller.signal.aborted)
            setTrackError(
              err instanceof Error && "status" in err && err.status === 422
                ? "Введите ссылку на аудио VK, например https://vk.ru/audio474499203_456961224."
                : errorMessage(err),
            );
        })
        .finally(() => {
          if (!controller.signal.aborted) setParsing(false);
        });
    }, 300);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [track]);
  const validHours =
    Number.isInteger(Number(hours)) &&
    Number(hours) >= 1 &&
    Number(hours) <= 2147483647;
  async function submit() {
    if (!name.trim() || !gridId || !audio || !validHours || busy || deletedGrid)
      return;
    setBusy(true);
    setError("");
    try {
      await onSave({
        name: name.trim(),
        grid_id: gridId,
        track_url: track,
        caption,
        photo_review_mode: reviewMode,
        publication_check_hours: Number(hours),
      });
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <form
      className="form-card"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <fieldset disabled={busy}>
        <label>
          Name
          <input
            required
            maxLength={200}
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </label>
        {!initial && (
          <>
            <label>
              Grid
              <select
                required
                value={deletedGrid ? "" : gridId}
                onChange={(e) => setGridId(e.target.value)}
              >
                <option value="">Выберите сетку</option>
                {gridId && !deletedGrid && !grids.data?.some((g) => g.id === gridId) && (
                  <option value={gridId}>
                    {selected.data?.name ?? "Выбранная сетка"}
                  </option>
                )}
                {grids.data?.map((g) => (
                  <option key={g.id} value={g.id}>
                    {g.name}
                  </option>
                ))}
              </select>
            </label>
            <State {...grids} retry={grids.reload}>
              {grids.data?.length === 0 && (
                <p>
                  Сеток на этой странице нет.{" "}
                  <Link to="/grids/new">Импортировать сетку</Link>
                </p>
              )}
            </State>
            <Pager
              page={gridPage}
              hasNext={grids.data?.length === 25}
              onPage={setGridPage}
              disabled={grids.loading}
            />
          </>
        )}
        {deletedGrid && <p role="alert">Сетка удалена. Выберите другую сетку.</p>}
        {gridId && !deletedGrid && (
          <State {...selected} retry={selected.reload}>
            {selected.data && (
              <p className="muted">
                {selected.data.community_count} communities ·{" "}
                {
                  selected.data.categories.filter((c) => c.category !== null)
                    .length
                }{" "}
                categories
              </p>
            )}
          </State>
        )}
        <label>
          VK audio link
          <input
            required
            maxLength={2048}
            type="url"
            value={track}
            placeholder="https://vk.ru/audio474499203_456961224"
            onChange={(e) => setTrack(e.target.value)}
          />
        </label>
        {parsing && <p role="status">Проверка ссылки…</p>}
        {audio && (
          <p className="success">
            ✓ Audio {audio.owner_id}_{audio.audio_id}
          </p>
        )}
        {trackError && <p role="alert">{trackError}</p>}
        <label>
          Фото
          <select
            value={reviewMode}
            onChange={(e) =>
              setReviewMode(e.target.value as "AUTO" | "REVIEW_BEFORE_SEND")
            }
          >
            <option value="AUTO">Автоматически</option>
            <option value="REVIEW_BEFORE_SEND">
              Проверить перед отправкой
            </option>
          </select>
        </label>
        <label>
          Caption <span className="muted">— необязательно</span>
          <textarea
            rows={4}
            maxLength={10000}
            value={caption}
            onChange={(e) => setCaption(e.target.value)}
          />
        </label>
        <label>
          Проверять публикацию в течение (часов)
          <input
            required
            type="number"
            min={1}
            max={2147483647}
            step={1}
            value={hours}
            onChange={(e) => setHours(e.target.value)}
          />
        </label>
        {!validHours && (
          <p role="alert">Введите целое число от 1 до 2147483647.</p>
        )}
        <p className="note">
          Сохранение создаёт черновик. Подготовка читает VK и подбирает фото.
          Отправленные предложки проверяются до конца указанного периода.
        </p>
        {error && <p role="alert">{error}</p>}
        <div className="actions">
          <button
            className="primary"
            disabled={
              busy ||
              !audio ||
              parsing ||
              !name.trim() ||
              !gridId ||
              deletedGrid ||
              !validHours ||
              selected.loading ||
              !!selected.error
            }
          >
            {busy ? "Сохранение…" : "Сохранить черновик"}
          </button>
          {onCancel && (
            <button type="button" onClick={onCancel}>
              Отмена
            </button>
          )}
        </div>
      </fieldset>
    </form>
  );
}
export function CampaignNewPage() {
  const navigate = useNavigate();
  return (
    <>
      <Link to="/campaigns">← Campaigns</Link>
      <h1>Новая кампания</h1>
      <CampaignForm
        onSave={async (body) => {
          const result = await campaignsApi.create(body);
          navigate(`/campaigns/${result.id}`);
        }}
      />
    </>
  );
}
export function PrepareButton({
  count,
  onPrepare,
}: {
  count: number;
  onPrepare: () => Promise<void>;
}) {
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function prepare() {
    setBusy(true);
    setError("");
    try {
      await onPrepare();
      setConfirm(false);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <button className="primary" onClick={() => setConfirm(true)}>
        Prepare campaign
      </button>
      {confirm && (
        <Confirm
          title="Подготовить кампанию"
          busy={busy}
          onCancel={() => setConfirm(false)}
          onConfirm={() => void prepare()}
        >
          <p>Будет создано {count} submissions.</p>
          <p>
            Это пока НЕ отправляет ничего в VK. Повторная подготовка не создаёт
            дубликаты.
          </p>
          {error && <p role="alert">{error}</p>}
        </Confirm>
      )}
    </>
  );
}
export function SubmissionTable({
  items,
  onChecked,
}: {
  items: Submission[];
  onChecked?: () => void;
}) {
  return items.length ? (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Community</th>
            <th>Category</th>
            <th>Account</th>
            <th>Media</th>
            <th>Status</th>
            <th>Attempts</th>
            <th>Result</th>
          </tr>
        </thead>
        <tbody>
          {items.map((s) => (
            <tr key={s.id}>
              <td>{s.community.domain}</td>
              <td>{categoryName(s.category)}</td>
              <td>{s.account_name ?? "—"}</td>
              <td>
                {s.media_asset_id ? (
                  <img
                    className="submission-photo"
                    src={mediaContentUrl(s.media_asset_id)}
                    alt={`Фото для ${s.community.domain}`}
                    loading="lazy"
                  />
                ) : (
                  (s.media_label ?? "—")
                )}
              </td>
              <td>
                <Badge
                  status={
                    s.status === "sending" &&
                    ["suggestion_readback_exhausted", "wall_post_outcome_unknown"].includes(s.error_code ?? "")
                      ? "review_required"
                      : s.status
                  }
                />
              </td>
              <td>{s.attempt_count}</td>
              <td>
                {s.published_post_url ? (
                  <>
                    <a
                      href={s.published_post_url}
                      target="_blank"
                      rel="noreferrer"
                    >
                      Публикация ↗
                    </a>
                    {s.error_code === "published_audio_unverified" && (
                      <span className="short-error">{s.error_message}</span>
                    )}
                  </>
                ) : s.error_code === "suggestion_withdrawn" ? (
                  <span className="short-error">
                    Удалено ботом: не опубликовали вовремя, перед новой
                    предложкой
                  </span>
                ) : s.error_code || s.error_message ? (
                  <span className="short-error">
                    {s.error_code && <strong>{s.error_code}: </strong>}
                    {s.error_message}
                  </span>
                ) : (
                  "—"
                )}
                {s.status === "published" && s.published_at && (
                  <div>{date(s.published_at)}</div>
                )}
                {s.status === "submitted" && onChecked && (
                  <PublicationCheckButton id={s.id} onChecked={onChecked} />
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ) : (
    <p className="empty">Submissions по выбранным фильтрам нет.</p>
  );
}

export function PublicationCheckButton({
  id,
  onChecked,
}: {
  id: string;
  onChecked: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  return (
    <>
      <button
        disabled={busy}
        onClick={async () => {
          setBusy(true);
          setMessage("");
          try {
            const result = await campaignsApi.checkPublication(id);
            if (result.evidence.result === "read_error") {
              setMessage(
                "Проверка временно недоступна. Статус публикации не изменён.",
              );
            }
            onChecked();
          } catch {
            setMessage("Проверка временно недоступна. Попробуйте позже.");
          } finally {
            setBusy(false);
          }
        }}
      >
        {busy ? "Проверка…" : "Проверить публикацию"}
      </button>
      {message && <p role="status">{message}</p>}
    </>
  );
}
export function SubmissionsPanel({
  campaign,
  revision,
  onChecked,
}: {
  campaign: Campaign;
  revision: number;
  onChecked?: () => void;
}) {
  const [page, setPage] = useState(1);
  const [status, setStatus] = useState("");
  const [category, setCategory] = useState<string | null>(null);
  const categories = useLoad(
    (signal) => gridsApi.detail(campaign.grid_id, signal),
    [campaign.grid_id],
  );
  const submissions = useLoad(
    (signal) =>
      campaignsApi.submissions(campaign.id, page, status, category, signal),
    [campaign.id, page, status, category, revision],
  );
  return (
    <section>
      <h2>Submissions</h2>
      <div className="filters">
        <label>
          Status
          <select
            value={status}
            onChange={(e) => {
              setStatus(e.target.value);
              setPage(1);
            }}
          >
            <option value="">All</option>
            {submissionStatuses.map((s) => (
              <option key={s} value={s}>
                {publicationLabel(s)}
              </option>
            ))}
          </select>
        </label>
        <label>
          Category
          <select
            value={category === null ? "all" : `category:${category}`}
            onChange={(e) => {
              setCategory(
                e.target.value === "all" ? null : e.target.value.slice(9),
              );
              setPage(1);
            }}
          >
            <option value="all">All</option>
            {categories.data?.categories.map((c) => (
              <option
                key={JSON.stringify(c.category)}
                value={`category:${c.category ?? ""}`}
              >
                {categoryName(c.category)}
              </option>
            ))}
          </select>
        </label>
      </div>
      {categories.error && (
        <p role="alert">
          {categories.error}{" "}
          <button onClick={categories.reload}>Повторить категории</button>
        </p>
      )}
      <State {...submissions} retry={submissions.reload}>
        {submissions.data && (
          <>
            <p className="muted">Найдено: {submissions.data.total}</p>
            <SubmissionTable
              items={submissions.data.items}
              onChecked={onChecked ?? submissions.reload}
            />
          </>
        )}
      </State>
      <Pager
        page={page}
        hasNext={page * 25 < (submissions.data?.total ?? 0)}
        onPage={setPage}
        disabled={submissions.loading}
      />
    </section>
  );
}
export function CampaignDetailPage() {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const [revision, setRevision] = useState(0);
  const [editing, setEditing] = useState(false);
  const [photoResult, setPhotoResult] = useState<MediaPlan>();
  const state = useLoad(
    (signal) => campaignsApi.detail(id, signal),
    [id, revision],
  );
  const stats = useLoad(
    (signal) => campaignsApi.stats(id, signal),
    [id, revision],
  );
  useEffect(() => {
    if (!state.data || !["running", "monitoring"].includes(state.data.status))
      return;
    const timer = setInterval(() => setRevision((n) => n + 1), 10000);
    return () => clearInterval(timer);
  }, [state.data?.status]);
  return (
    <>
      <Link to="/campaigns">← Campaigns</Link>
      {photoResult?.campaign_id === id && (
        <PhotoPlanResult result={photoResult} />
      )}
      <State {...state} retry={state.reload}>
        {state.data && (
          <>
            <div className="page-heading">
              <h1>{state.data.name}</h1>
              <div className="actions">
                <Badge status={state.data.status} />
                <Link to={`/campaign-progress?campaign=${id}`}>Прогресс кампании</Link>
                <CampaignActions
                  campaign={state.data}
                  onStopped={() => setRevision((n) => n + 1)}
                  onDeleted={() => navigate("/campaigns")}
                />
              </div>
            </div>
            {editing && state.data.status === "draft" ? (
              <CampaignForm
                initial={state.data}
                onCancel={() => setEditing(false)}
                onSave={async ({ grid_id: _gridId, ...body }) => {
                  await campaignsApi.patch(id, body);
                  setEditing(false);
                  setRevision((n) => n + 1);
                }}
              />
            ) : (
              <>
                <dl className="details">
                  <dt>Grid</dt>
                  <dd>
                    <Link to={`/grids/${state.data.grid_id}`}>
                      {state.data.grid_name}
                    </Link>
                  </dd>
                  <dt>Communities</dt>
                  <dd>{state.data.community_count}</dd>
                  <dt>Track</dt>
                  <dd>{state.data.track_url}</dd>
                  <dt>Caption</dt>
                  <dd className="caption">{state.data.caption || "—"}</dd>
                  <dt>Publication window</dt>
                  <dd>{state.data.publication_check_hours} часов</dd>
                  <dt>Created</dt>
                  <dd>{date(state.data.created_at)}</dd>
                </dl>
                <div className="actions">
                  {state.data.status === "draft" ? (
                    <>
                      <button onClick={() => setEditing(true)}>
                        Редактировать
                      </button>
                    </>
                  ) : null}
                </div>
                {state.data.status === "ready" && (
                  <details>
                    <summary>Диагностика подбора</summary>
                    <PhotoPlanButton
                      campaignId={id}
                      showResult={false}
                      onPlanned={(result) => {
                        setPhotoResult(result);
                        setRevision((n) => n + 1);
                      }}
                    />
                  </details>
                )}
              </>
            )}
            <CampaignWorkflow
              campaign={state.data}
              onChanged={() => setRevision((n) => n + 1)}
            />
            <CampaignReports key={id} campaignId={id} />
            {!state.data.is_dry_run && (
              <details
                open={
                  state.data.status === "running" ||
                  (state.data.status === "ready" &&
                    state.data.preparation_state === "ready")
                }
              >
                <summary>Отправка</summary>
                <CampaignSendControls
                  campaign={state.data}
                  revision={revision}
                  onChanged={() => setRevision((n) => n + 1)}
                />
              </details>
            )}
            <details
              open={["completed", "failed", "cancelled", "monitoring"].includes(
                state.data.status,
              )}
            >
              <summary>Результаты</summary>
              {stats.data && (
                <p>
                  Фото: {stats.data.media_assigned ?? 0} / {stats.data.total} ·
                  Уникальных: {stats.data.media_unique ?? 0} · Без фото:{" "}
                  {stats.data.total - (stats.data.media_assigned ?? 0)}
                </p>
              )}
              <State {...stats} retry={stats.reload}>
                {stats.data && (
                  <div className="metrics">
                    <div>
                      <span>Total</span>
                      <strong>{stats.data.total}</strong>
                    </div>
                    {submissionStatuses.map((s) => (
                      <div key={s}>
                        <span>{publicationLabel(s)}</span>
                        <strong>
                          {s === "sending"
                            ? Math.max(0, (stats.data?.statuses[s] ?? 0) - (stats.data?.send_verification_required ?? 0))
                            : stats.data?.statuses[s]}
                        </strong>
                      </div>
                    ))}
                    {!!stats.data.send_verification_required && (
                      <div>
                        <span>Нужна проверка</span>
                        <strong>{stats.data.send_verification_required}</strong>
                      </div>
                    )}
                  </div>
                )}
              </State>
              <CampaignResults id={id} revision={revision} />
              <SubmissionsPanel
                key={id}
                campaign={state.data}
                revision={revision}
                onChecked={() => setRevision((n) => n + 1)}
              />
            </details>
          </>
        )}
      </State>
    </>
  );
}
