import axios from "axios";

import { getAppEnv } from "../config/env";

/**
 * 统一 HTTP 客户端实例（Step 01 基础设施占位）。
 */
export const httpClient = axios.create({
  baseURL: getAppEnv().apiBaseUrl,
  timeout: 15_000,
  headers: {
    "Content-Type": "application/json",
  },
});
