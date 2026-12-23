# up.sh <workspace dir> [docker args...] -- [uploader args...]: one uploader run like AkôFlow's local runtime (512 MiB unless MEM is set)
ws=$1; shift; da=(); while [ $# -gt 0 ] && [ "$1" != "--" ]; do da+=("$1"); shift; done; shift
docker run --rm --network host --add-host host.docker.internal:127.0.0.1 --memory "${MEM:-512m}" --memory-swap "${MEM:-512m}" -v "$ws:/w" -w /w \
  -e AWS_ACCESS_KEY_ID=akoflowtest -e AWS_SECRET_ACCESS_KEY=akoflowtest123 -e AWS_ENDPOINT_URL=http://host.docker.internal:9000 -e AWS_DEFAULT_REGION=us-east-1 \
  "${da[@]}" akoflow-uploader:local akoflow-upload "$@"
