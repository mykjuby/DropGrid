import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { campaignsApi } from "./api/campaigns";
import type { Campaign, Stats } from "./api/types";
import { CampaignProgressPage } from "./campaign-progress";

afterEach(() => vi.restoreAllMocks());

it("shows saved VK receipts independently of confirmation and switches campaigns", async () => {
  const latest = {
    id: "latest",
    name: "Timoha try 1",
    status: "running",
    community_count: 439,
    started_at: "2026-12-12T01:12:00Z",
  } as Campaign;
  const previous = { ...latest, id: "previous", name: "TRY1" };
  const stats: Stats = {
    total: 439,
    statuses: {
      pending: 0,
      sending: 389,
      submitted: 36,
      published: 4,
      not_found: 0,
      failed: 8,
      skipped: 2,
    },
    media_assigned: 437,
    vk_receipts: 429,
    send_confirmed: 40,
    send_verification_required: 389,
  };
  vi.spyOn(campaignsApi, "list").mockResolvedValue([latest, previous]);
  vi.spyOn(campaignsApi, "detail").mockImplementation(async (id) =>
    id === latest.id ? latest : previous,
  );
  const loadStats = vi.spyOn(campaignsApi, "stats").mockResolvedValue(stats);
  vi.spyOn(campaignsApi, "preparation").mockResolvedValue(null);
  render(
    <MemoryRouter>
      <CampaignProgressPage />
    </MemoryRouter>,
  );
  expect(await screen.findByRole("heading", { name: latest.name })).toBeVisible();
  expect(screen.getByRole("progressbar", { name: "VK вернул ID поста" }))
    .toHaveAttribute("value", "429");
  expect(screen.getByRole("progressbar", { name: "Отправка подтверждена" }))
    .toHaveAttribute("value", "40");
  expect(screen.getByRole("progressbar", { name: "Опубликовано" }))
    .toHaveAttribute("value", "4");
  expect(screen.getByText("389")).toBeVisible();
  expect(screen.getByText("Отправка завершена · нужна проверка")).toBeVisible();

  await userEvent.selectOptions(screen.getByLabelText("Кампания"), previous.id);
  expect(await screen.findByRole("heading", { name: previous.name })).toBeVisible();
  expect(loadStats).toHaveBeenLastCalledWith(previous.id, expect.any(AbortSignal));
});
