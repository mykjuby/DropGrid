import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { CampaignReports } from "./campaign-reports";
import { reportsApi, type CampaignReport, type ReportEntry } from "./api/reports";
const entry = (views: number | null): ReportEntry => ({
  community_name: `Group ${views ?? "unknown"}`, community_domain: `g${views ?? "unknown"}`,
  post_url: `https://vk.com/wall-100_${views ?? 1}`, published_at: "2026-12-10T10:00:00Z",
  checked_at: "2026-12-11T10:00:00Z", views,
  bucket: views === null ? "unavailable" : views >= 300 ? "gte300" : "lt300",
  reason: views === null ? "views_unavailable" : null, track_warning: views === 300,
});
const report: CampaignReport = {
  id: "r1", campaign_id: "c1", campaign_name: "TRY1", state: "ready", threshold: 300, min_views: 0, excluded_count: 0,
  created_at: "2026-12-11T10:00:00Z", finished_at: "2026-12-11T10:00:01Z",
  error_code: null, published_count: 4, gte300_count: 1, lt300_count: 2,
  unavailable_count: 1, total_views: 599, duplicates_omitted: 0,
  entries: [entry(300), entry(299), entry(0), entry(null)],
};
afterEach(() => vi.restoreAllMocks());
it("separates inclusive threshold from low counts and unknown data", async () => {
  vi.spyOn(reportsApi, "list").mockResolvedValue([report]);
  vi.spyOn(reportsApi, "detail").mockResolvedValue(report);
  const create = vi.spyOn(reportsApi, "create");
  render(<CampaignReports campaignId="c1" />);
  const high = await screen.findByRole("region", { name: "300 просмотров и больше" });
  const low = screen.getByRole("region", { name: "Меньше 300 просмотров" });
  const unknown = screen.getByRole("region", { name: "Нет данных о просмотрах" });
  expect(within(high).getByText("300")).toBeInTheDocument();
  expect(within(high).queryByText("299")).not.toBeInTheDocument();
  expect(within(low).getByText("299")).toBeInTheDocument();
  expect(within(low).getByText("0")).toBeInTheDocument();
  expect(within(unknown).queryByText("0")).not.toBeInTheDocument();
  expect(within(unknown).getByText("VK не вернул просмотры")).toBeInTheDocument();
  expect(within(high).getByText("Есть предупреждение о треке")).toBeInTheDocument();
  const link = within(high).getByRole("link", { name: "Открыть пост ↗" });
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
  expect(within(high).getByRole("link", { name: "Скачать CSV" })).toHaveAttribute("href", expect.stringContaining("bucket=gte300"));
  expect(within(low).getByRole("link", { name: "Скачать CSV" })).toHaveAttribute("href", expect.stringContaining("bucket=lt300"));
  expect(create).not.toHaveBeenCalled();
});
it("creates only after explicit click", async () => {
  vi.spyOn(reportsApi, "list").mockResolvedValue([]);
  vi.spyOn(reportsApi, "detail").mockResolvedValue(report);
  const create = vi.spyOn(reportsApi, "create").mockResolvedValue(report);
  render(<CampaignReports campaignId="c1" />);
  expect(create).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Создать отчёт" }));
  await screen.findByRole("region", { name: "300 просмотров и больше" });
  expect(create).toHaveBeenCalledExactlyOnceWith("c1", { min_views: 0, threshold: 300 });
});
it("polls collection to completion without starting another job", async () => {
  const collecting = { ...report, state: "collecting" as const };
  vi.spyOn(reportsApi, "list").mockResolvedValueOnce([collecting]).mockResolvedValue([report]);
  vi.spyOn(reportsApi, "detail").mockResolvedValueOnce(collecting).mockResolvedValue(report);
  const create = vi.spyOn(reportsApi, "create");
  render(<CampaignReports campaignId="c1" />);
  await screen.findByRole("status");
  expect(screen.getByRole("button", { name: "Собираем просмотры…" })).toBeDisabled();
  await screen.findByRole("region", { name: "300 просмотров и больше" }, { timeout: 4000 });
  expect(screen.getByRole("button", { name: "Создать отчёт" })).toBeEnabled();
  expect(create).not.toHaveBeenCalled();
});
it("shows interruption without exports and allows a new report", async () => {
  const failed = { ...report, state: "failed" as const };
  vi.spyOn(reportsApi, "list").mockResolvedValue([failed]);
  vi.spyOn(reportsApi, "detail").mockResolvedValue(failed);
  render(<CampaignReports campaignId="c1" />);
  await screen.findByText("Сбор отчёта прерван. Создайте новый отчёт.");
  expect(screen.queryByText("Скачать весь отчёт CSV")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Создать отчёт" })).toBeEnabled();
});

it("uses configurable bounds and excludes low posts from visible lists", async () => {
  const custom: CampaignReport = {
    ...report, id: "custom", min_views: 60, threshold: 250, excluded_count: 1,
    total_views: 559, entries: [
      { ...entry(250), bucket: "gte300" },
      { ...entry(249), bucket: "lt300" },
      { ...entry(60), bucket: "lt300" },
      { ...entry(59), bucket: "excluded" },
    ],
  };
  vi.spyOn(reportsApi, "list").mockResolvedValue([]);
  vi.spyOn(reportsApi, "detail").mockResolvedValue(custom);
  const create = vi.spyOn(reportsApi, "create").mockResolvedValue(custom);
  render(<CampaignReports campaignId="c1" />);
  const user = userEvent.setup();
  const min = screen.getByRole("spinbutton", { name: "Учитывать от, просмотров" });
  const split = screen.getByRole("spinbutton", { name: "Верхняя группа от, просмотров" });
  await user.clear(min); await user.type(min, "60");
  await user.clear(split); await user.type(split, "250");
  await user.click(screen.getByRole("button", { name: "Создать отчёт" }));
  const high = await screen.findByRole("region", { name: "250 просмотров и больше" });
  const low = screen.getByRole("region", { name: "От 60 до 249 просмотров" });
  expect(within(high).getByText("250")).toBeInTheDocument();
  expect(within(low).getByText("60")).toBeInTheDocument();
  expect(within(low).getByText("249")).toBeInTheDocument();
  expect(screen.queryByText("Group 59")).not.toBeInTheDocument();
  expect(create).toHaveBeenCalledExactlyOnceWith("c1", { min_views: 60, threshold: 250 });
});

it("prevents overlapping or empty ranges", async () => {
  vi.spyOn(reportsApi, "list").mockResolvedValue([]);
  const create = vi.spyOn(reportsApi, "create");
  render(<CampaignReports campaignId="c1" />);
  const user = userEvent.setup();
  const min = screen.getByRole("spinbutton", { name: "Учитывать от, просмотров" });
  await user.clear(min); await user.type(min, "300");
  expect(screen.getByRole("button", { name: "Создать отчёт" })).toBeDisabled();
  expect(screen.getByRole("alert")).toHaveTextContent("верхний порог больше минимума");
  expect(create).not.toHaveBeenCalled();
});
