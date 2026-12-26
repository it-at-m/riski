import type ConfigResponse from "@/types/ConfigResponse";

import { getAPIBaseURL } from "@/util/constants";

export default class SystemClient {
  static async getConfig(): Promise<ConfigResponse> {
    const isMockMode = import.meta.env.MODE === "development";
    if (isMockMode) {
      return {
        version: "0.1.0-dev",
        frontend_version: "0.1.0-dev",
        title: "RIS KI-Suche (Beta-Version)",
        documentation_url: "https://ki.muenchen.de",
        limitations_url:
          "https://ki.muenchen.de/ki-systeme/riski#risiken-und-limitierungen",
        contact_url: "https://risi.muenchen.de/risi/service/kontakt",
        impressum_url: "https://risi.muenchen.de/risi/service/impressum",
        townhallbulletin_url: "https://stadt.muenchen.de/infos/ru-aboservice.html"
      };
    }

    const url = `${getAPIBaseURL()}/api/config`;
    const response = await fetch(url);
    if (!response.ok) {
      throw new Error(`Failed to fetch config: ${response.statusText}`);
    }
    return await response.json();
  }
}
