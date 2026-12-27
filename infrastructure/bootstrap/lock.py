import argparse

import boto3


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("endpoint")
    parser.add_argument("--table", default="scoring-locks")
    args = parser.parse_args()
    db = boto3.client("dynamodb", endpoint_url=args.endpoint, region_name="ru-central1")
    try:
        db.create_table(
            TableName=args.table,
            AttributeDefinitions=[{"AttributeName": "LockID", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "LockID", "KeyType": "HASH"}],
            BillingMode="PAY_PER_REQUEST",
        )
    except db.exceptions.ResourceInUseException:
        pass
    db.get_waiter("table_exists").wait(TableName=args.table)


if __name__ == "__main__":
    main()
