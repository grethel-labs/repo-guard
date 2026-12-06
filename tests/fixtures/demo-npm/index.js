const _ = require("lodash");

/** The keys of a user that may be shown to others. */
function publicProfile(user) {
  return _.pick(user, ["name", "city"]);
}

module.exports = { publicProfile };
