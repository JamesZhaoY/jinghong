export function mentionedSites(text: string) {
  const tokens = text.matchAll(/(?:^|[^a-z0-9._@:/-])((?:https?:\/\/)?(?:localhost|(?:[a-z0-9-]+\.)+[a-z0-9-]+)(?::\d{1,5})?)(?![a-z0-9_@:-]|\.[a-z0-9-])(?:[/?#][^\s，。；]*)?/gi);
  return Array.from(tokens, (match) => match[1].toLowerCase().replace(/^https?:\/\//, ""));
}
