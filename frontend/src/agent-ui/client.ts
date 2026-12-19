import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import type { AgentSummary, AgentUiClient } from "./AgentProvider";

export function presentSummary(data: components["schemas"]["Summary"]): AgentSummary {
  const agent = data.agent;
  return {
    queued: data.queued,
    claimed: data.claimed,
    answeredUnseen: data.answered_unseen,
    agent: {
      name: agent.name,
      state: agent.state,
      iconUrl: /^\/agent-ui\/icon\.svg(?:\?v=[a-z0-9_]{1,64})?$/.test(agent.icon_url ?? "") ? agent.icon_url : null,
      lastHeardAt: agent.last_heard_at,
      tokenName: agent.token_name,
    },
  };
}

export const agentUiClient: AgentUiClient = {
  async getSummary(signal) {
    const { data, error } = await api.GET("/agent-requests/summary", { signal });
    if (!data) throw new Error(errorDetail(error));
    return presentSummary(data);
  },
  async getSettings(signal) {
    const { data, error } = await api.GET("/config/agent-ui", { signal });
    if (!data) throw new Error(errorDetail(error));
    return {
      enabled: data.agent_ui_enabled,
      customName: data.agent_ui_name,
      icon: data.agent_ui_icon ?? null,
      expireDays: data.agent_ui_expire_days,
      publicUrl: data.public_url,
    };
  },
  async send(body) {
    const { data, error } = await api.POST("/agent-requests", { body });
    if (!data) throw new Error(errorDetail(error));
    return { id: data.id };
  },
  async clear() {
    const { error } = await api.POST("/agent-requests/clear");
    if (error) throw new Error(errorDetail(error));
  },
  async getQuestions(signal) {
    const { data, error } = await api.GET("/agent-requests/questions", { signal });
    if (!data) throw new Error(errorDetail(error));
    return data;
  },
  async save(changes) {
    const { error } = await api.PUT("/config", {
      body: {
        agent_ui_enabled: changes.enabled,
        agent_ui_name: changes.customName,
        agent_ui_icon: changes.icon,
        agent_ui_expire_days: changes.expireDays,
      },
    });
    if (error) throw new Error(errorDetail(error));
  },
};
