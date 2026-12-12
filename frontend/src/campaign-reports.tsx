import { useEffect, useState } from "react";
import { reportsApi, type CampaignReport, type ReportBucket, type ReportEntry } from "./api/reports";
import { campaignReportExportUrl, errorMessage } from "./api/client";
import { date, State, useLoad } from "./shared";

const reasons: Record<string, string> = {
  identity_missing: "Нет подтверждённой ссылки на публикацию",
  credentials_unavailable: "Аккаунт недоступен",
  post_unavailable: "Пост недоступен",
  views_unavailable: "VK не вернул просмотры",
  vk_unavailable: "Не удалось получить ответ VK",
  timeout: "Истекло время сбора",
};

function ReportList({ title, bucket, report }: {
  title: string; bucket: ReportBucket; report: CampaignReport;
}) {
  const entries = report.entries.filter((e) => e.bucket === bucket);
  return (
    <section className="report-list" aria-label={title}>
      <div className="report-heading">
        <h3>{title} · {entries.length}</h3>
        <a href={campaignReportExportUrl(report.campaign_id, report.id, bucket)}>Скачать CSV</a>
      </div>
      {entries.length ? <div className="table-wrap"><table>
        <thead><tr><th>Сообщество</th><th>Публикация</th><th>Просмотры</th><th>Дата публикации</th><th>Дата замера</th><th>Примечание</th></tr></thead>
        <tbody>{entries.map((entry, index) => <ReportRow key={`${entry.post_url}-${index}`} entry={entry} />)}</tbody>
      </table></div> : <p className="note">В этом списке пока нет публикаций.</p>}
    </section>
  );
}

function ReportRow({ entry }: { entry: ReportEntry }) {
  return <tr>
    <td>{entry.community_name}</td>
    <td>{entry.post_url ? <a href={entry.post_url} target="_blank" rel="noopener noreferrer">Открыть пост ↗</a> : "—"}</td>
    <td>{entry.views === null ? "—" : entry.views.toLocaleString("ru-RU")}</td>
    <td>{entry.published_at ? date(entry.published_at) : "—"}</td>
    <td>{entry.checked_at ? date(entry.checked_at) : "—"}</td>
    <td>{entry.reason && <span>{reasons[entry.reason] ?? "Нет данных"}</span>}
      {entry.track_warning && <span className="short-error">Есть предупреждение о треке</span>}
    </td>
  </tr>;
}

export function CampaignReports({ campaignId }: { campaignId: string }) {
  const [minViews, setMinViews] = useState("0");
  const [threshold, setThreshold] = useState("300");
  const minimum = Number(minViews), split = Number(threshold);
  const validRanges = minViews !== "" && threshold !== "" && Number.isInteger(minimum) && Number.isInteger(split)
    && minimum >= 0 && split > minimum && split <= 2147483647;
  const [selected, setSelected] = useState("");
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");
  const history = useLoad((signal) => reportsApi.list(campaignId, signal), [campaignId]);
  const report = useLoad((signal) => selected
    ? reportsApi.detail(campaignId, selected, signal) : Promise.resolve(null), [campaignId, selected]);
  const current = report.data?.id === selected ? report.data : null;
  useEffect(() => {
    if (current) { setMinViews(String(current.min_views)); setThreshold(String(current.threshold)); }
  }, [current?.id]);
  useEffect(() => {
    if (!selected && history.data?.length) setSelected(history.data[0].id);
  }, [selected, history.data]);
  const active = history.data?.find((r) => r.state === "collecting")?.id
    ?? (current?.state === "collecting" ? current.id : undefined);
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => {
      history.reload();
      if (active === selected) report.reload();
    }, 2000);
    return () => clearInterval(timer);
  }, [active, selected]);
  async function create() {
    if (!validRanges) return;
    setCreating(true); setError("");
    try {
      const created = await reportsApi.create(campaignId, { min_views: minimum, threshold: split });
      setSelected(created.id);
      history.reload(); report.reload();
    } catch (e) { setError(errorMessage(e)); }
    finally { setCreating(false); }
  }
  return <section className="campaign-reports">
    <div className="report-heading">
      <h2>Отчёт по кампании</h2>
      <button onClick={create} disabled={creating || !!active || !validRanges}>
        {creating ? "Создаём отчёт…" : active ? "Собираем просмотры…" : "Создать отчёт"}
      </button>
    </div>
    <p className="note">Только подтверждённые публикации. Отчёт сохраняет просмотры на момент замера; предложки на модерации в него не входят.</p>
    <div className="report-heading">
      <label>Учитывать от, просмотров
        <input type="number" min="0" max="2147483646" step="1" value={minViews} disabled={creating || !!active}
          onChange={(e) => setMinViews(e.target.value)} />
      </label>
      <label>Верхняя группа от, просмотров
        <input type="number" min="1" max="2147483647" step="1" value={threshold} disabled={creating || !!active}
          onChange={(e) => setThreshold(e.target.value)} />
      </label>
    </div>
    {validRanges ? <p className="note">Списки: {minimum}–{split - 1} и {split}+. Меньше {minimum} просмотров не учитываем в списках, сумме и CSV. Пороги сохраняются с новым отчётом.</p>
      : <p role="alert">Укажите целые числа: минимум не меньше 0, верхний порог больше минимума.</p>}
    {error && <p role="alert">{error}</p>}
    <State {...history} retry={history.reload}>
      {!!history.data?.length && <label>Сохранённые отчёты
        <select aria-label="Сохранённые отчёты" value={selected} onChange={(e) => setSelected(e.target.value)}>
          {history.data.map((r) => <option key={r.id} value={r.id}>{date(r.created_at)} · {r.published_count} публикаций</option>)}
        </select>
      </label>}
    </State>
    <State {...report} retry={report.reload}>
      {current?.state === "collecting" && <p role="status">Собираем просмотры из VK. Обычно это занимает несколько секунд; сбор ограничен по времени.</p>}
      {current?.state === "failed" && <p role="alert">Сбор отчёта прерван. Создайте новый отчёт.</p>}
      {current?.state === "ready" && <>
        <p>Замер завершён: {current.finished_at ? date(current.finished_at) : "—"}. Публикаций учтено: {current.published_count - current.excluded_count}. Сумма доступных просмотров: {current.total_views.toLocaleString("ru-RU")}.</p>
        <p className="note">Сумма просмотров постов не является уникальным охватом. Отсутствие данных не считается нулём просмотров.</p>
        <a href={campaignReportExportUrl(campaignId, current.id, "all")}>Скачать весь отчёт CSV</a>
        {!!current.duplicates_omitted && <p className="note">Повторных ссылок исключено: {current.duplicates_omitted}.</p>}
        {!!current.excluded_count && <p className="note">Не учтено публикаций с просмотрами ниже {current.min_views}: {current.excluded_count}.</p>}
        <ReportList title={`${current.threshold} просмотров и больше`} bucket="gte300" report={current} />
        <ReportList title={current.min_views === 0 ? `Меньше ${current.threshold} просмотров` : `От ${current.min_views} до ${current.threshold - 1} просмотров`} bucket="lt300" report={current} />
        {!!current.unavailable_count && <ReportList title="Нет данных о просмотрах" bucket="unavailable" report={current} />}
      </>}
    </State>
  </section>;
}
