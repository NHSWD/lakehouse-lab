# $1 is the port, $2 the user; the password comes on stdin
read -r PGPASSWORD
export PGPASSWORD
psql "host=cube port=$1 user=$2 dbname=cube connect_timeout=10" -Atc 'SELECT 1' 2>&1 | tail -1
