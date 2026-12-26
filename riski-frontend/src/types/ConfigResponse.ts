export default interface ConfigResponse {
  version: string;
  frontend_version: string;
  title: string;
  documentation_url: string;
  /** Missing if the backend is older than the frontend. */
  limitations_url?: string;
  contact_url: string;
  impressum_url: string;
  townhallbulletin_url: string;
}

