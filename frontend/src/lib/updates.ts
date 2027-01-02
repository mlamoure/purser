import { queryOptions } from "@tanstack/react-query";
import { api, errorDetail } from "./api";

export const updatesQuery = queryOptions({
  queryKey: ["server-updates"],
  queryFn: async () => {
    const { data, error } = await api.GET("/updates");
    if (error) throw new Error(errorDetail(error));
    return data;
  },
});
