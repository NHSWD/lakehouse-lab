# $1 is the database, $2 the SQL
psql -U postgres -d "$1" -Atc "$2"
