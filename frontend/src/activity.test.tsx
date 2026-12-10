import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import {
  ActivityCard,
  ActivityIndicator,
  ActivityPage,
  ActivityProvider,
  activityApi,
} from "./activity";
const row = {
  id: "p1",
  kind: "preview",
  label: "Сравнение фото · Honda",
  state: "running" as const,
  stage: "Ранжируем по стилю",
  current: 7,
  total: 12,
  percent: 58,
  started_at: "2026-10-09T10:00:00Z",
  updated_at: "2026-10-09T10:00:14Z",
  elapsed_seconds: 14,
  target_url: "/communities/c1",
  message: null,
  counters: { photos: 12 },
};
afterEach(() => vi.useRealTimers());
it("shows a scheduled upload retry as waiting without a spinner", () => {
  render(
    <MemoryRouter>
      <ActivityCard
        row={{
          ...row,
          kind: "sending",
          state: "waiting",
          stage: "Ожидаем повторной загрузки фото",
          next_attempt_at: "2026-12-10T12:00:00Z",
        }}
      />
    </MemoryRouter>,
  );
  expect(screen.getByText("Ожидание")).toBeInTheDocument();
  expect(screen.getByText(/Следующая попытка:/)).toBeInTheDocument();
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
});
it("renders actual progress, timestamps and target link", () => {
  render(
    <MemoryRouter>
      <ActivityCard row={row} />
    </MemoryRouter>,
  );
  expect(screen.getByText(/7 \/ 12/)).toBeInTheDocument();
  expect(screen.getByRole("progressbar")).toHaveAttribute("value", "58");
  expect(screen.getByRole("link")).toHaveAttribute("href", "/communities/c1");
});
it("shows active count, then idle warning without treating history as running", async () => {
  vi.spyOn(activityApi, "list").mockResolvedValue([row]);
  const view = render(
    <MemoryRouter>
      <ActivityProvider>
        <ActivityIndicator />
        <ActivityPage />
      </ActivityProvider>
    </MemoryRouter>,
  );
  await screen.findByText(/1 процесса/);
  view.unmount();
  vi.mocked(activityApi.list).mockResolvedValue([
    { ...row, state: "warning", message: "Откройте результат" },
  ]);
  render(
    <MemoryRouter>
      <ActivityProvider>
        <ActivityIndicator />
        <ActivityPage />
      </ActivityProvider>
    </MemoryRouter>,
  );
  await screen.findByText("Откройте результат");
  expect(
    screen.getByRole("link", { name: /Нет активных задач/ }),
  ).toBeInTheDocument();
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
});
it("notifies completion from the global poll on any page", async () => {
  vi.spyOn(activityApi, "list")
    .mockResolvedValueOnce([row])
    .mockResolvedValue([{ ...row, state: "success" }]);
  render(
    <MemoryRouter>
      <ActivityProvider>
        <ActivityIndicator />
        <p>Other page</p>
      </ActivityProvider>
    </MemoryRouter>,
  );
  await screen.findByText(/1 процесса/);
  expect(
    await screen.findByRole("status", {}, { timeout: 5000 }),
  ).toHaveTextContent("Готово: Сравнение фото · Honda");
});
it("explains partial media preparation as a warning with saved photo counts", async () => {
  vi.spyOn(activityApi, "list")
    .mockResolvedValueOnce([{ ...row, kind: "media", label: "Подготовка медиа · xabkr" }])
    .mockResolvedValue([
      {
        ...row,
        kind: "media",
        label: "Подготовка медиа · xabkr",
        state: "warning",
        current: 9,
        total: 12,
        message: "Собрано 9 из 12 референсных фото. Найденные фото сохранены.",
      },
    ]);
  render(
    <MemoryRouter>
      <ActivityProvider><ActivityIndicator /></ActivityProvider>
    </MemoryRouter>,
  );
  await screen.findByText(/1 процесса/);
  const notice = await screen.findByRole("status", {}, { timeout: 5000 });
  expect(notice).toHaveTextContent("С предупреждением: Подготовка медиа · xabkr");
  expect(notice).toHaveTextContent("9 из 12");
  expect(notice).not.toHaveTextContent("Не завершено");
  expect(notice).not.toHaveTextContent("Готово:");
});
it("shows moderation waiting without an active spinner, progress or zero-second duration", async () => {
  vi.spyOn(activityApi, "list").mockResolvedValue([
    {
      ...row,
      kind: "campaign",
      state: "waiting",
      stage: "Ожидаем модерацию",
      elapsed_seconds: 0,
    },
  ]);
  render(
    <MemoryRouter>
      <ActivityProvider>
        <ActivityIndicator />
        <ActivityPage />
      </ActivityProvider>
    </MemoryRouter>,
  );
  await screen.findByText("Ожидание");
  expect(screen.getByText(/Ожидаем модерацию/)).toBeInTheDocument();
  expect(
    screen.getByRole("link", { name: /Нет активных задач/ }),
  ).toBeInTheDocument();
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  expect(screen.queryByText(/0 сек\./)).not.toBeInTheDocument();
  expect(document.querySelector(".activity-spinner")).not.toBeInTheDocument();
});

it("shows exhausted send verification without an active spinner", () => {
  render(<MemoryRouter><ActivityCard row={{...row, kind: "sending", state: "warning", stage: "Нужна проверка отправленного поста", message: "VK вернул ID поста. Повторно отправлять пост нельзя."}} /></MemoryRouter>);
  expect(screen.getByText(/Нужна проверка отправленного поста/)).toBeInTheDocument();
  expect(screen.getByText(/Повторно отправлять пост нельзя/)).toBeInTheDocument();
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
});
