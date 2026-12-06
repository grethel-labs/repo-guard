import { useState } from "react";
import type { Change } from "../types";
import { Card, Loading, useApp, useLoad } from "../ui";
import { ChangeTable } from "./parts";

export function Changes() {
  const { t } = useApp();
  const [scope, setScope] = useState<"open" | "all">("open");
  const { data, error } = useLoad<Change[]>(`changes?scope=${scope}`, 10_000);
  return (
    <Card
      title={t("changes")}
      actions={
        <div className="switch" role="group">
          <button type="button" className={scope === "open" ? "on" : ""} onClick={() => setScope("open")}>
            {t("open")}
          </button>
          <button type="button" className={scope === "all" ? "on" : ""} onClick={() => setScope("all")}>
            {t("all")}
          </button>
        </div>
      }
    >
      {data ? <ChangeTable changes={data} withRepository /> : <Loading error={error} />}
    </Card>
  );
}
