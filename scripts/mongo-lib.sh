# shellcheck shell=bash
# mongo-lib.sh - authenticated access to the lab's MongoDB. Source it, do not run it.
#
# The passwords live only in the Kubernetes Secret open5gs/mongodb-auth, which start-lab.sh
# generates. The MongoDB pod gets them as environment variables, so they never appear in a
# command line or in git. Everything here also works on a pod from before authentication, so an
# old cluster can be backed up first.
MONGO_NS=open5gs
MONGO_POD=mongodb-0

# Creates the Secret once. An existing one is never changed: the data was written with it.
mongo_ensure_secret() {
    kubectl -n "$MONGO_NS" get secret mongodb-auth >/dev/null 2>&1 && return 0
    local root app
    root="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    app="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    kubectl create -f - <<SECRET
apiVersion: v1
kind: Secret
metadata:
  name: mongodb-auth
  namespace: ${MONGO_NS}
stringData:
  root-password: "${root}"
  open5gs-password: "${app}"
  db-uri: "mongodb://open5gs:${app}@mongodb:27017/open5gs"
SECRET
}

MONGO_LOGIN='if (process.env.MONGO_ROOT_PASSWORD) db.getSiblingDB("admin").auth("root", process.env.MONGO_ROOT_PASSWORD);'

# mongo_eval JAVASCRIPT: runs it as the administrator
mongo_eval() {
    kubectl -n "$MONGO_NS" exec -i "$MONGO_POD" -- mongosh --quiet --eval "${MONGO_LOGIN} $1"
}

# mongo_tool mongodump|mongorestore ARGS...: stdin and stdout are passed through
mongo_tool() {
    kubectl -n "$MONGO_NS" exec -i "$MONGO_POD" -- bash -c '
        if [ -n "${MONGO_ROOT_PASSWORD:-}" ]; then
            exec "$0" --username root --authenticationDatabase admin \
                --config <(printf "password: \"%s\"\n" "$MONGO_ROOT_PASSWORD") "$@"
        fi
        exec "$0" "$@"' "$@"
}

# Creates the two users if they are missing. mongod lets a local client create the first user
# while there is none (the "localhost exception"), so this works for an empty database and for
# data from before authentication alike. The data itself is not touched.
mongo_ensure_users() {
    local try
    # shellcheck disable=SC2016
    for try in $(seq "${MONGO_WAIT_TRIES:-30}"); do
        if kubectl -n "$MONGO_NS" exec "$MONGO_POD" -- mongosh --quiet --eval '
            const env = process.env, admin = db.getSiblingDB("admin"), app = db.getSiblingDB("open5gs");
            const login = () => { try { return admin.auth("root", env.MONGO_ROOT_PASSWORD).ok === 1; } catch (e) { return false; } };
            if (!login()) {
                admin.createUser({user: "root", pwd: env.MONGO_ROOT_PASSWORD, roles: ["root"]});
                if (!login()) throw new Error("cannot log in as root");
            }
            const user = {pwd: env.MONGO_OPEN5GS_PASSWORD, roles: [{role: "readWrite", db: "open5gs"}]};
            if (app.getUser("open5gs")) app.updateUser("open5gs", user);
            else app.createUser({user: "open5gs", ...user});' >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    echo "MongoDB users could not be set up. If the Secret mongodb-auth was lost or replaced, see" >&2
    echo "docs/OPERATIONS.md, 'MongoDB authentication'." >&2
    return 1
}
