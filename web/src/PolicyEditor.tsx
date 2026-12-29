// One editor for the default policy and for the policy of a repository. A field left
// on "default" is not stored, so it follows the level above.

import type { Policy } from "./types";
import { Field, useApp } from "./ui";

const KINDS = ["patch", "minor", "major", "pin", "digest", "lockfile", "other"];
const REVIEWERS = ["security", "behaviour", "scope"];

type Overrides = Partial<Policy>;

export function PolicyEditor(props: {
  value: Overrides;
  base: Policy;
  onChange: (value: Overrides) => void;
}) {
  const { t } = useApp();
  const { value, base } = props;

  const set = <K extends keyof Policy>(key: K, next: Policy[K] | undefined) => {
    const copy: Overrides = { ...value };
    if (next === undefined) {
      delete copy[key];
    } else {
      copy[key] = next;
    }
    props.onChange(copy);
  };

  const choice = <K extends keyof Policy>(key: K, label: string, options: [string, string][]) => {
    const fallback = options.find(([option]) => option === String(base[key]))?.[1] ?? String(base[key]);
    const pick = (text: string) => {
      const found = text === "true" ? true : text === "false" ? false : text;
      set(key, text === "" ? undefined : (found as Policy[K]));
    };
    return (
      <Field label={label}>
        <select value={value[key] === undefined ? "" : String(value[key])} onChange={(event) => pick(event.target.value)}>
          <option value="">
            {t("default")}: {fallback}
          </option>
          {options.map(([option, text]) => (
            <option key={option} value={option}>
              {text}
            </option>
          ))}
        </select>
      </Field>
    );
  };

  const amount = (
    key: "max_rounds" | "minimum_release_age_days" | "scan_interval_hours" | "max_open_changes",
    label: string,
    min: number,
    max: number,
  ) => (
    <Field label={label}>
      <input
        type="number"
        min={min}
        max={max}
        value={value[key] ?? ""}
        placeholder={String(base[key])}
        onChange={(event) => set(key, event.target.value === "" ? undefined : Number(event.target.value))}
      />
    </Field>
  );

  const list = (key: "automerge" | "reviewers", label: string, options: string[]) => {
    const own = value[key];
    const shown = own ?? base[key];
    const toggle = (option: string) => {
      const next = shown.includes(option) ? shown.filter((item) => item !== option) : [...shown, option];
      set(key, options.filter((item) => next.includes(item)));
    };
    return (
      <fieldset className="field">
        <legend className="label">{label}</legend>
        <div className="checks">
          {options.map((option) => (
            <label key={option} className="check">
              <input type="checkbox" checked={shown.includes(option)} onChange={() => toggle(option)} />
              {option}
            </label>
          ))}
          {own !== undefined && (
            <button type="button" className="plain" onClick={() => set(key, undefined)}>
              {t("default")}
            </button>
          )}
        </div>
      </fieldset>
    );
  };

  const checks = () => {
    const own = value.required_checks;
    const shown = own ?? base.required_checks;
    const change = (index: number, field: "name" | "app", text: string) =>
      set(
        "required_checks",
        shown.map((item, at) => (at === index ? { ...item, [field]: text } : item)),
      );
    return (
      <fieldset className="field">
        <legend className="label">{t("requiredChecks")}</legend>
        {shown.map((item, index) => (
          // Rows have no identity of their own; they are only added and removed.
          <div className="checks" key={index}>
            <input aria-label={t("checkName")} placeholder={t("checkName")} value={item.name} onChange={(event) => change(index, "name", event.target.value)} />
            <input aria-label={t("checkApp")} placeholder={t("checkApp")} value={item.app} onChange={(event) => change(index, "app", event.target.value)} />
            <button type="button" className="plain" onClick={() => set("required_checks", shown.filter((_, at) => at !== index))}>
              {t("remove")}
            </button>
          </div>
        ))}
        <div className="checks">
          <button type="button" className="plain" onClick={() => set("required_checks", [...shown, { name: "", app: "" }])}>
            {t("add")}
          </button>
          {own !== undefined && (
            <button type="button" className="plain" onClick={() => set("required_checks", undefined)}>
              {t("default")}
            </button>
          )}
        </div>
        <span className="hint">{t("requiredChecksHint")}</span>
      </fieldset>
    );
  };

  const yesNo: [string, string][] = [
    ["true", t("yes")],
    ["false", t("no")],
  ];

  return (
    <div className="grid">
      {list("automerge", t("automerge"), KINDS)}
      {choice("own_tests", t("ownTests"), [
        ["required", t("yes")],
        ["off", t("no")],
      ])}
      {choice("write_tests", t("writeTests"), yesNo)}
      {choice("review", t("review"), [
        ["agents", t("yes")],
        ["none", t("no")],
      ])}
      {list("reviewers", t("reviewers"), REVIEWERS)}
      {amount("max_rounds", t("maxRounds"), 0, 10)}
      {choice("require_ci", t("requireCi"), [
        ["always", t("ciAlways")],
        ["when-present", t("ciWhenPresent")],
        ["never", t("ciNever")],
      ])}
      {checks()}
      {choice("ci_files", t("ciFiles"), [
        ["human", t("ciFilesHuman")],
        ["auto", t("ciFilesAuto")],
      ])}
      {choice("merge_method", t("mergeMethod"), [
        ["squash", "squash"],
        ["merge", "merge"],
        ["rebase", "rebase"],
      ])}
      {amount("minimum_release_age_days", t("releaseAge"), 0, 90)}
      {amount("scan_interval_hours", t("scanInterval"), 1, 720)}
      {choice("scan_on_push", t("scanOnPush"), yesNo)}
      {choice("build_wrappers", t("buildWrappers"), yesNo)}
      {amount("max_open_changes", t("maxOpen"), 1, 50)}
    </div>
  );
}
