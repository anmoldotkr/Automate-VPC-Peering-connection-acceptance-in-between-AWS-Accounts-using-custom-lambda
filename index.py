import json
import boto3
import urllib3

http = urllib3.PoolManager()

def send_response(event, context, status, data):
    response_body = {
        'Status': status,
        'Reason': 'Check CloudWatch Logs',
        'PhysicalResourceId': context.log_stream_name,
        'StackId': event['StackId'],
        'RequestId': event['RequestId'],
        'LogicalResourceId': event['LogicalResourceId'],
        'Data': data
    }
    http.request(
        'PUT',
        event['ResponseURL'],
        body=json.dumps(response_body),
        headers={'Content-Type': ''}
    )

"""
Uses STS to assume an IAM role in the ACCEPTER (peer) AWS account,
then returns an EC2 client scoped to that account + region.
This is needed because VPC peering have two separate AWS accounts.
"""
def assume_role(role_arn, region):
    sts = boto3.client('sts')
    assumed = sts.assume_role(
        RoleArn=role_arn,
        RoleSessionName='VpcPeeringSession'
    )
    creds = assumed['Credentials']

    # Return an EC2 client authenticated as the assumed role in the accepter account
    return boto3.client(
        'ec2',
        region_name=region,
        aws_access_key_id=creds['AccessKeyId'],
        aws_secret_access_key=creds['SecretAccessKey'],
        aws_session_token=creds['SessionToken']
    )


# Fetches the CIDR block of a given VPC
def get_vpc_cidr(ec2, vpc_id):
    vpc = ec2.describe_vpcs(VpcIds=[vpc_id])['Vpcs'][0]
    return vpc['CidrBlock']


# Returns True if two CIDR ranges overlap (peering would be invalid)
def cidr_overlap(cidr1, cidr2):
    import ipaddress
    return ipaddress.ip_network(cidr1).overlaps(ipaddress.ip_network(cidr2))

# Returns all route tables associated with a given VPC
def get_route_tables(ec2, vpc_id):
    rts = ec2.describe_route_tables(
        Filters=[{'Name': 'vpc-id', 'Values': [vpc_id]}]
    )['RouteTables']
    return rts

# Avoids duplicate route errors
def route_exists(rt, cidr):
    for route in rt.get('Routes', []):
        if route.get('DestinationCidrBlock') == cidr:
            return True
    return False

# Adds a peering route to a route table, silently skips if it already exists,
def create_route_if_not_exists(ec2, rt_id, cidr, peering_id):
    try:
        ec2.create_route(
            RouteTableId=rt_id,
            DestinationCidrBlock=cidr,
            VpcPeeringConnectionId=peering_id   # traffic to 'cidr' goes through the peering link
        )
        print(f"Route added in {rt_id}")
    except Exception as e:
        if "RouteAlreadyExists" in str(e):
            print(f"Route already exists in {rt_id}")
        else:
            raise

"""
MAIN HANDLER — triggered by CloudFormation as a custom resource.
  CREATE → accept peering + validate CIDRs + wire up routes
  DELETE → tear down the peering connection
"""
def lambda_handler(event, context):
    try:
        print("EVENT:", json.dumps(event))
        props = event['ResourceProperties']
        request_type = event['RequestType']

        peering_id   = props['PeeringConnectionId']
        requester_vpc = props['RequesterVpcId']
        accepter_vpc  = props['AccepterVpcId']
        accepter_role = props['AccepterRoleArn']  
        region        = props['Region']      

        # EC2 client for the requester account (uses Lambda's own execution role)
        requester_ec2 = boto3.client('ec2', region_name=region)
        # EC2 client for the accepter account (uses cross-account assumed role)
        accepter_ec2  = assume_role(accepter_role, region)

        if request_type == "Create":

            # Accept the pending peering request from the accepter account's side
            accepter_ec2.accept_vpc_peering_connection(
                VpcPeeringConnectionId=peering_id
            )

            # Fetch both VPC CIDRs
            cidr_req = get_vpc_cidr(requester_ec2, requester_vpc)
            cidr_acc = get_vpc_cidr(accepter_ec2, accepter_vpc)

            if cidr_overlap(cidr_req, cidr_acc):
                raise Exception("CIDR blocks overlap. Cannot peer.")

            # Discover all route tables in both VPCs
            req_rts = get_route_tables(requester_ec2, requester_vpc)
            acc_rts = get_route_tables(accepter_ec2, accepter_vpc)

            # In the REQUESTER's route tables, add a route pointing traffic destined for the accepter's CIDR through the peering link
            for rt in req_rts:
                if not route_exists(rt, cidr_acc):
                    create_route_if_not_exists(
                        requester_ec2, rt['RouteTableId'], cidr_acc, peering_id
                    )

            # In the ACCEPTER's route tables, add a route pointing traffic destined for the requester's CIDR back through the peering link
            for rt in acc_rts:
                if not route_exists(rt, cidr_req):
                    create_route_if_not_exists(
                        accepter_ec2, rt['RouteTableId'], cidr_req, peering_id
                    )

        elif request_type == "Delete":
            # Delete the peering connection entirely & routes are auto-removed
            cidr_req = get_vpc_cidr(requester_ec2, requester_vpc)
            cidr_acc = get_vpc_cidr(accepter_ec2, accepter_vpc)


            # delete routes from REQUESTER route tables
            req_rts = get_route_tables(requester_ec2,requester_vpc)

            for rt in req_rts:
                try:
                    requester_ec2.delete_route(
                        RouteTableid=rt['RouteTableId'],
                        DestinationCidrBlock=cidr_acc 
                    )
                    print(f"Deleted route in {rt['RouteTableId']}")
                except Exception as e:
                    print(f"Route not found or already deleted: {str(e)}")
            
            # delete routes from Accepter route tables
            acc_rts = get_route_tables(accepter_ec2,accepter_vpc)
            for rt in acc_rts:
                try:
                    accepter_ec2.delete_route(
                        RouteTableId=rt['RouteTableId'],
                        DestinationCidrBlock=cidr_req
                    )
                    print(f"Deleted route in {rt['RouteTableId']}")
                except Exception as e:
                    print(f"Route not found or already deleted: {str(e)}")

            accepter_ec2.delete_vpc_peering_connection(
                VpcPeeringConnectionId=peering_id
            )

        send_response(event, context, "SUCCESS", {"PeeringId": peering_id})

    except Exception as e:
        print("ERROR:", str(e))
        send_response(event, context, "FAILED", {"Error": str(e)})