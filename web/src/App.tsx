import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "./api";
import { type Language, initialLanguage, rememberLanguage, translator } from "./i18n";
import { Change } from "./pages/Change";
import { Changes } from "./pages/Changes";
import { Login } from "./pages/Login";
import { Overview } from "./pages/Overview";
import { Repositories } from "./pages/Repositories";
import { Repository } from "./pages/Repository";
import { Settings } from "./pages/Settings";
import { Link, navigate, usePath } from "./router";
import type { Session } from "./types";
import { type AppContext, Context, Loading, message } from "./ui";

export function App() {
  const [language, setLanguage] = useState<Language>(initialLanguage);
  const [session, setSession] = useState<Session | null>(null);
  const [error, setError] = useState("");
  const path = usePath();

  const refresh = useCallback(() => {
    api.get<Session>("session").then(setSession, (problem: unknown) => setError(message(problem)));
  }, []);

  useEffect(refresh, [refresh]);
  useEffect(() => rememberLanguage(language), [language]);

  const context = useMemo<AppContext>(
    () => ({ language, t: translator(language), signedOut: refresh }),
    [language, refresh],
  );
  const { t } = context;

  if (session === null) {
    return (
      <Context.Provider value={context}>
        <main className="center">
          <Loading error={error} />
        </main>
      </Context.Provider>
    );
  }
  if (session.user === null) {
    return (
      <Context.Provider value={context}>
        <Login setup={session.setup_needed} codeNeeded={session.setup_code_needed} onDone={refresh} />
      </Context.Provider>
    );
  }

  const signOut = () => {
    void api.post("logout").then(() => {
      navigate("/");
      refresh();
    });
  };
  const tabs: [string, string][] = [
    ["/", t("overview")],
    ["/repositories", t("repositories")],
    ["/changes", t("changes")],
    ["/settings", t("settings")],
  ];
  const active = (to: string) => (to === "/" ? path === "/" : path.startsWith(to));

  return (
    <Context.Provider value={context}>
      <header className="top">
        <Link to="/" className="brand">
          <img src="/icon.svg" alt="" width="28" height="28" />
          <span>repo-guard</span>
        </Link>
        <nav aria-label="Main">
          {tabs.map(([to, label]) => (
            <Link key={to} to={to} className={active(to) ? "tab active" : "tab"}>
              {label}
            </Link>
          ))}
        </nav>
        <div className="row top-end">
          <select
            aria-label={t("language")}
            value={language}
            onChange={(event) => setLanguage(event.target.value === "de" ? "de" : "en")}
          >
            <option value="en">English</option>
            <option value="de">Deutsch</option>
          </select>
          <span className="quiet">{session.user}</span>
          <button type="button" className="plain" onClick={signOut}>
            {t("signOut")}
          </button>
        </div>
      </header>
      <main className="page">{page(path)}</main>
      <footer className="foot quiet">repo-guard {session.version}</footer>
    </Context.Provider>
  );
}

function page(path: string) {
  const parts = path.split("/").filter(Boolean);
  const id = Number(parts[1]);
  if (parts[0] === "repositories") {
    return parts.length > 1 && Number.isInteger(id) ? <Repository id={id} /> : <Repositories />;
  }
  if (parts[0] === "changes") {
    return parts.length > 1 && Number.isInteger(id) ? <Change id={id} /> : <Changes />;
  }
  if (parts[0] === "settings") {
    return <Settings />;
  }
  return <Overview />;
}
