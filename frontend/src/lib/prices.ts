import { api, errorDetail } from "./api";

/** GET /prices/status (read scope): the price job's state, every symbol's
 * newest close and the configured benchmarks. Shared by Settings (the
 * summary and the status card) and the Performance tab's "Compare with". */
export const priceStatusQuery = {
  queryKey: ["price-status"],
  queryFn: async () => {
    const { data, error: err } = await api.GET("/prices/status");
    if (err) throw new Error(errorDetail(err));
    return data;
  },
};
