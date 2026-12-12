import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { campaignsApi } from "./api/campaigns";
import { Badge, Pager, State, useLoad } from "./shared";

function Counter({
  label,
  count,
  total,
}: {
  label: string;
  count: number;
  total: number;
}) {
  return (
    <div>
      <span>{label}</span>
      <strong>
        {count} / {total}
      </strong>
      {total > 0 && <progress aria-label={label} value={count} max={total} />}
    </div>
  );
}

function CampaignProgress({ id }: { id: string }) {
  const [revision, setRevision] = useState(0);
  const state = useLoad(
    (signal) =>
      Promise.all([
        campaignsApi.detail(id, signal),
        campaignsApi.stats(id, signal),
        campaignsApi.preparation(id, signal),
      ]),
    [id, revision],
  );
  useEffect(() => {
    const timer = setInterval(() => setRevision((value) => value + 1), 10000);
    return () => clearInterval(timer);
  }, []);

  const [campaign, stats, preparation] = state.data ?? [];
  const jobActive =
    preparation?.state === "queued" || preparation?.state === "running";
  const needsReview = stats?.send_verification_required ?? 0;
  const pending = stats?.statuses.pending ?? 0;
  const inFlight = Math.max(0, (stats?.statuses.sending ?? 0) - needsReview);
  const reviewOnly =
    campaign?.status === "running" && pending === 0 && inFlight === 0 && needsReview > 0;
  const total = stats?.total || campaign?.community_count || 0;
  return (
    <State {...state} retry={state.reload}>
      {campaign && stats && (
        <section className="activity-card" aria-label="Прогресс выбранной кампании">
          <div className="activity-heading">
            <h2>{campaign.name}</h2>
            <div className="actions">
              {reviewOnly ? (
                <span className="badge review_required">
                  Отправка завершена · нужна проверка
                </span>
              ) : (
                <Badge status={campaign.status} />
              )}
              <Link to={`/campaigns/${campaign.id}`}>Открыть кампанию</Link>
            </div>
          </div>
          {jobActive && preparation && (
            <p role="status">
              {preparation.state === "queued"
                ? "Подготовка фото в очереди"
                : preparation.stage === "communities"
                  ? "Изучаем паблики и референсы"
                  : "Подбираем фото"}{" "}
              · {preparation.completed} / {preparation.total}
            </p>
          )}
          {preparation?.state === "failed" && (
            <p role="alert">Подготовку фото не удалось завершить.</p>
          )}
          <div className="metrics campaign-progress-metrics">
            <Counter label="Фото назначены" count={stats.media_assigned ?? 0} total={total} />
            <Counter label="VK вернул ID поста" count={stats.vk_receipts ?? 0} total={total} />
            <Counter label="Отправка подтверждена" count={stats.send_confirmed ?? 0} total={total} />
            <Counter label="Опубликовано" count={stats.statuses.published ?? 0} total={total} />
          </div>
          <dl className="campaign-progress-counts">
            <div>
              <dt>В очереди</dt>
              <dd>{campaign.started_at ? pending : 0}</dd>
            </div>
            <div>
              <dt>В обработке</dt>
              <dd>{inFlight}</dd>
            </div>
            <div>
              <dt>Ждут публикации</dt>
              <dd>{stats.statuses.submitted ?? 0}</dd>
            </div>
            <div>
              <dt>Нужна проверка</dt>
              <dd>{needsReview}</dd>
            </div>
            <div>
              <dt>Ошибки</dt>
              <dd>{stats.statuses.failed ?? 0}</dd>
            </div>
            <div>
              <dt>Пропущено</dt>
              <dd>{stats.statuses.skipped ?? 0}</dd>
            </div>
            {!!stats.statuses.not_found && (
              <div>
                <dt>Публикация не найдена</dt>
                <dd>{stats.statuses.not_found}</dd>
              </div>
            )}
          </dl>
          {needsReview > 0 && (
            <p className="note">
              Для этих отправок нужна ручная проверка. DropGrid не отправит их повторно.
            </p>
          )}
        </section>
      )}
    </State>
  );
}

export function CampaignProgressPage() {
  const [params, setParams] = useSearchParams();
  const [page, setPage] = useState(1);
  const state = useLoad((signal) => campaignsApi.list(page, signal), [page]);
  const campaigns = state.data ?? [];
  const selected = params.get("campaign") || campaigns[0]?.id;
  return (
    <>
      <h1>Прогресс кампаний</h1>
      <State {...state} retry={state.reload}>
        {campaigns.length ? (
          <label>
            Кампания
            <select
              value={selected}
              onChange={(event) => setParams({ campaign: event.target.value })}
            >
              {selected && !campaigns.some((campaign) => campaign.id === selected) && (
                <option value={selected}>Выбранная кампания</option>
              )}
              {campaigns.map((campaign) => (
                <option key={campaign.id} value={campaign.id}>
                  {campaign.name}
                </option>
              ))}
            </select>
          </label>
        ) : !selected && (
          <div className="empty">
            Кампаний пока нет. <Link to="/campaigns/new">Создать кампанию</Link>
          </div>
        )}
      </State>
      {(page > 1 || campaigns.length === 25) && (
        <Pager
          page={page}
          hasNext={campaigns.length === 25}
          onPage={(next) => {
            if (selected && !params.get("campaign"))
              setParams({ campaign: selected }, { replace: true });
            setPage(next);
          }}
          disabled={state.loading}
        />
      )}
      {selected && <CampaignProgress key={selected} id={selected} />}
    </>
  );
}
