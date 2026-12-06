import { useState } from "react";
import { api } from "../api";
import { Link, navigate } from "../router";
import type { Connection, Repository } from "../types";
import { Badge, Card, Field, Form, Loading, Result, Time, useAction, useApp, useLoad } from "../ui";

export function Repositories() {
  const { t } = useApp();
  const repositories = useLoad<Repository[]>("repositories", 15_000);
  const connections = useLoad<Connection[]>("connections");
  const [connection, setConnection] = useState("");
  const [fullName, setFullName] = useState("");
  const action = useAction();

  const chosen = connection || String(connections.data?.[0]?.id ?? "");
  const add = () => {
    void action.run(async () => {
      const made = await api.post<{ id: number }>("repositories", {
        connection_id: Number(chosen),
        full_name: fullName.trim(),
      });
      navigate(`/repositories/${made.id}`);
    });
  };

  return (
    <>
      <Card title={t("repositories")}>
        {repositories.data ? (
          repositories.data.length === 0 ? (
            <p className="quiet">{t("none")}</p>
          ) : (
            <div className="scroll">
              <table>
                <thead>
                  <tr>
                    <th>{t("repository")}</th>
                    <th>{t("connection")}</th>
                    <th>{t("knownVulnerabilities")}</th>
                    <th>{t("openChanges")}</th>
                    <th>{t("lastScan")}</th>
                  </tr>
                </thead>
                <tbody>
                  {repositories.data.map((repository) => (
                    <tr key={repository.id}>
                      <td>
                        <Link to={`/repositories/${repository.id}`}>{repository.full_name}</Link>{" "}
                        {!repository.enabled && <Badge value="closed" text={t("disable")} />}
                        {repository.last_error && <Badge value="error" />}
                      </td>
                      <td>{repository.connection}</td>
                      <td>
                        {repository.findings > 0 ? (
                          <Badge value="error" text={String(repository.findings)} />
                        ) : (
                          repository.findings
                        )}
                      </td>
                      <td>{repository.open_changes}</td>
                      <td className="nowrap">
                        <Time at={repository.last_scan_at} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )
        ) : (
          <Loading error={repositories.error} />
        )}
      </Card>
      <Card title={t("addRepository")}>
        {connections.data && connections.data.length === 0 ? (
          <p className="quiet">
            <Link to="/settings">{t("stepConnection")}</Link>
          </p>
        ) : (
          <Form onSubmit={add} className="form inline">
            <Field label={t("connection")}>
              <select value={chosen} onChange={(event) => setConnection(event.target.value)} required>
                {(connections.data ?? []).map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name} ({item.kind})
                  </option>
                ))}
              </select>
            </Field>
            <Field label={t("fullName")}>
              <input
                value={fullName}
                onChange={(event) => setFullName(event.target.value)}
                pattern="[^\s/]+(/[^\s/]+)+"
                title="owner/name"
                required
              />
            </Field>
            <button type="submit" disabled={action.busy || !chosen}>
              {t("add")}
            </button>
            <Result error={action.error} />
          </Form>
        )}
      </Card>
    </>
  );
}
