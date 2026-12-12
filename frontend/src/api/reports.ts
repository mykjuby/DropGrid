import { request } from "./client";

export type ReportBucket = "gte300" | "lt300" | "unavailable" | "excluded";
export type ReportEntry = {
  community_name: string;
  community_domain: string;
  post_url: string | null;
  published_at: string | null;
  views: number | null;
  checked_at: string | null;
  bucket: ReportBucket;
  reason: string | null;
  track_warning: boolean;
};
export type ReportSummary = {
  id: string;
  campaign_id: string;
  campaign_name: string;
  state: "collecting" | "ready" | "failed";
  threshold: number;
  min_views: number;
  excluded_count: number;
  created_at: string;
  finished_at: string | null;
  error_code: string | null;
  published_count: number;
  gte300_count: number;
  lt300_count: number;
  unavailable_count: number;
  total_views: number;
  duplicates_omitted: number;
};
export type CampaignReport = ReportSummary & { entries: ReportEntry[] };
export const reportsApi = {
  list: (id: string, signal?: AbortSignal) =>
    request<ReportSummary[]>(`/campaigns/${id}/reports`, { signal }),
  create: (id: string, options: { min_views: number; threshold: number }) =>
    request<CampaignReport>(`/campaigns/${id}/reports`, { method: "POST", body: JSON.stringify(options) }),
  detail: (id: string, report: string, signal?: AbortSignal) =>
    request<CampaignReport>(`/campaigns/${id}/reports/${report}`, { signal }),
};
