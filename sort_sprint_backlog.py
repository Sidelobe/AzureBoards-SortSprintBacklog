#!/usr/bin/python3
"""
Python 3.x script to sort the Azure Sprint Backlog based on some criteria
"""

import sys
import requests
import base64
import json
import re
from collections import namedtuple

# Maximum number of work items / operations the Azure DevOps batch APIs
# ('workitemsbatch' and '$batch') accept in a single request.
AZURE_BATCH_MAX_SIZE = 200

def prio_rank(value):
        """
        Convert a priority field value to a sortable number (lower = more important).
        Handles integers (2), numeric strings ("2") and picklist strings ("2 - High").
        Missing or unparsable values sort last.
        """
        m = re.match(r'\s*(\d+)', str(value))
        return int(m.group(1)) if m else 99

def sort_work_item_table(work_item_ancestry_table):
        """
        Sort a work item table based on certain criteria. 
        TODO: make this generic, i.e. with "SortingCriterion_Type"
        """
        
        # --> This is for a customized CMMI process
        # Hierarchy: 
        # 1. Issues
        # 2. 'Disruptions'
        # 3. Bugs
        # 4. 'Planning Items' - order of (grand)parent Epic's (if applicable) stack rank
        # 5. Any other work items (Requirements, 'Activities'):
        #          - grandparent Epic's stack rank
        #          - then parent Feature priority
        #          - then work item's priority  TODO: consider using item's stack rank instead

        work_item_ancestry_table.sort(key=lambda x: (x.item_type != 'Issue',  # NOTE: use != achieve desired result
                                                    x.item_type != 'Disruption', 
                                                    x.item_type != 'Bug', 
                                                    x.item_type != 'Planning Item' and x.grandparent_stackrank is not None and int(x.grandparent_stackrank), 
                                                    x.grandparent_stackrank is not None and int(x.grandparent_stackrank),
                                                    prio_rank(x.parent_prio),
                                                    prio_rank(x.item_prio)),
                                    reverse=False)

class StackRankSorter():
    def __init__(self, config):
        self.organization = config['organization']
        self.project = config['project']
        self.team = config['team']
        pat = config['pat']
        self.encoded_pat = base64.b64encode(f":{pat}".encode()).decode()
        self.priority_field = config['field_priority']
        self.stackrank_field = config['field_stackrank']        
        self.session = requests.Session()  # Reuse a single HTTP connection (keep-alive) across all requests
        self.result_text = "" # to give feedback to user
        self.result_num_epics = None
        self.result_num_features = None
        self.result_dryRun = ""

    def sort_backlog(self, iteration_path, dryRun=False):
        self.result_text = ""
        self.result_num_epics = 0
        self.result_num_features = 0
        self.result_dryRun = ""

        # Get hierarchy as 'family tree' (includes grandparent's stack rank)
        work_item_ancestry_table = self.get_work_item_ancestrytable(iteration_path)
        if work_item_ancestry_table is None:
            self.result_text = "Nothing to sort: Iteration contains no work items."
        else:
            sort_work_item_table(work_item_ancestry_table)

            # DryRun: Pretty-print results instead of applying order
            if dryRun:
                self.result_dryRun = StackRankSorter.pretty_print_table(work_item_ancestry_table)

            else:
                # Update Stack Rank to match new order
                work_item_ids_ordered = [item.item_id for item in work_item_ancestry_table]
                self.update_stack_rank(work_item_ids_ordered)

                self.result_text = "Backlog items reordered successfully."

        # Gather number of Epics and Features in Iteration
        num_epics_features = StackRankSorter.get_num_epics_features(work_item_ancestry_table)
        self.result_num_epics = num_epics_features[0]
        self.result_num_features = num_epics_features[1]

    def get_iterations(self, getCurrentIterationOnly=False):
        """
        Returns a list of all iterations, obtained through the REST API.
        """

        headers_query = {
            "Content-Type": "application/json",
            "Authorization": f"Basic {self.encoded_pat}"
        }

        # Get all available iterations
        url = f"https://dev.azure.com/{self.organization}/{self.project}/{self.team}/_apis/work/teamsettings/iterations?$depth=3&api-version=7.1"
        if getCurrentIterationOnly:
            url += f"&$timeframe=current"
        
        response = self.session.get(url, headers=headers_query)
        if response.status_code != 200:
            self.result_text = f"Connection problem - returned {response.status_code} ({response.reason})" 
            return None

        response_json = response.json()
        if response_json['count'] == 0:
            self.result_text = "No iterations found"
            return None

        if not ('value' in response_json):
            print("Could not read value from response... ")
            print(json.dumps(response_json, indent=2))
            return None

        return [item["path"] for item in response_json['value']]

    def get_work_item_ancestrytable(self, iteration_path):
        """
        Get work items in the sprint and their details including parent/grandparent links with prios and stack rank
        """
        
        headers_query = {
            "Content-Type": "application/json",
            "Authorization": f"Basic {self.encoded_pat}"
        }

        # Step 1: Get work items in the sprint
        # https://learn.microsoft.com/en-us/azure/devops/boards/queries/wiql-syntax?view=azure-devops
        #
        # NOTE: we avoid having to explcitly specifying "Requirement" or "User Story" or any custom work items by
        #       working via elimination instead.
        #
        query_url = f"https://dev.azure.com/{self.organization}/{self.project}/_apis/wit/wiql?api-version=7.0"
        query = {
            "query": f"""
            SELECT [System.Id]
            FROM WorkItems
            WHERE [System.IterationPath] = '{iteration_path}' 
                AND [System.WorkItemType] != 'Task' 
                AND [System.WorkItemType] != 'Feature'
                AND [System.WorkItemType] != 'Epic'
            """
        }
        response = self.session.post(query_url, json=query, headers=headers_query)
        if response.status_code != 200:
            return None
        work_item_ids = [item["id"] for item in response.json()["workItems"]]

        if not work_item_ids: 
            return None # Iteration contains no work items
        
        # Step 2: Get details including parent links and stack rank (single batched call)
        work_items = self.get_work_items_batch(
            work_item_ids,
            ["System.Id", "System.WorkItemType", "System.Title", "System.Parent", self.priority_field],
            headers_query)

        # Step 3: Batch-fetch ALL parents at once (instead of one request per item)
        parent_ids = {item['fields']['System.Parent']
                          for item in work_items
                             if 'System.Parent' in item['fields']}
        parent_ids = sorted(parent_ids)
        
        parents = self.get_work_items_batch(
            parent_ids,
            ["System.Id", "System.Title", "System.Parent", "System.IterationPath", self.priority_field],
            headers_query)
        parents_by_id = {p['id']: p for p in parents}

        # Step 4: Batch-fetch ALL grandparents at once
        grandparent_ids = {p['fields']['System.Parent']
                              for p in parents
                                 if 'System.Parent' in p['fields']}
        grandparent_ids = sorted(grandparent_ids)
        
        grandparents = self.get_work_items_batch(
            grandparent_ids,
            ["System.Id", "System.Title", "System.IterationPath", self.stackrank_field],
            headers_query)
        grandparents_by_id = {g['id']: g for g in grandparents}

        # Step 5: Build the ancestry table purely in-memory (no more network calls)
        fields = ('item_id', 'item_title', 'item_type', 'item_prio', 'parent', 'parent_prio', 'grandparent', 'grandparent_title', 'grandparent_stackrank')
        AncestryInfoTable = namedtuple('AncestryInfoTable', fields, defaults=(None,) * len(fields))
        work_item_ancestry_table = []

        for item in work_items:
            item_id = item['id']
            item_type = None
            if 'System.WorkItemType' in item['fields']:
                item_type = item['fields']['System.WorkItemType']

            item_title = ""
            if 'System.Title' in item['fields']:
                item_title = item['fields']['System.Title']

            item_prio = None
            if self.priority_field in item['fields']:
                item_prio = item['fields'][self.priority_field]

            if 'System.Parent' not in item['fields']:
                work_item_ancestry_table.append(AncestryInfoTable(item_id=item_id, item_title=item_title, item_type=item_type, item_prio=item_prio))
                continue # safely skip items without parent

            parent = item['fields']['System.Parent']
            item_parent = parents_by_id.get(parent)
            parent_prio = None
            if item_parent is not None and self.priority_field in item_parent['fields']:
                parent_prio = item_parent['fields'][self.priority_field]

            if item_parent is None or 'System.Parent' not in item_parent['fields']:
                work_item_ancestry_table.append(AncestryInfoTable(item_id=item_id, item_title=item_title, item_type=item_type, item_prio=item_prio, 
                                                                parent=parent, parent_prio=parent_prio))
                continue # safely skip items without parent

            grandparent = item_parent['fields']['System.Parent']
            item_grandparent = grandparents_by_id.get(grandparent)

            grandparent_title = ""
            grandparent_stack_rank = None
            if item_grandparent is not None:
                if 'System.Title' in item_grandparent['fields']:
                    grandparent_title = item_grandparent['fields']['System.Title']
                if self.stackrank_field in item_grandparent['fields']:
                    grandparent_stack_rank = item_grandparent['fields'][self.stackrank_field]

            node = AncestryInfoTable(item_id=item_id, item_type=item_type, item_title=item_title, item_prio=item_prio, parent=parent, parent_prio=parent_prio, 
                                    grandparent=grandparent, grandparent_title=grandparent_title, grandparent_stackrank=grandparent_stack_rank)
            work_item_ancestry_table.append(node)

        return (work_item_ancestry_table)

    def get_work_items_batch(self, ids, fields, headers):
        """
        Fetch details for many work items in as few requests as possible.
        The Azure DevOps 'workitemsbatch' API accepts up to AZURE_BATCH_MAX_SIZE ids
        per call, so we chunk accordingly and concatenate the results.
        """
        if not ids:
            return []

        url = f"https://dev.azure.com/{self.organization}/_apis/wit/workitemsbatch?api-version=7.0"
        result = []
        for start in range(0, len(ids), AZURE_BATCH_MAX_SIZE):
            chunk = ids[start:start + AZURE_BATCH_MAX_SIZE]
            body = {
                "ids": chunk, 
                "fields": fields, 
                "expand": "Relations"
            }
            response = self.session.post(url, json=body, headers=headers)
            result.extend(response.json().get('value', []))
        return result

    def update_stack_rank(self, work_item_ids_ordered):
        """
        Update the stack rank of the give work items so they reflect the given order.
        Uses the Work Items '$batch' endpoint to apply all updates in as few
        requests as possible (up to AZURE_BATCH_MAX_SIZE operations per request).
        """
        headers_batch = {
            "Content-Type": "application/json",
            "Authorization": f"Basic {self.encoded_pat}"
        }
        url = f"https://dev.azure.com/{self.organization}/_apis/wit/$batch?api-version=7.0"

        # Build one PATCH sub-request per work item
        batch_requests = []
        for i, item_id in enumerate(work_item_ids_ordered):
            patch_data = [
                {
                    "op": "add",
                    "path": f"/fields/{self.stackrank_field}",
                    "value": 10000 + i  # or any ranking logic
                }
            ]
            batch_requests.append({
                "method": "PATCH",
                "uri": f"/_apis/wit/workitems/{item_id}?api-version=7.0",
                "headers": {"Content-Type": "application/json-patch+json"},
                "body": patch_data
            })

        # The '$batch' endpoint accepts up to AZURE_BATCH_MAX_SIZE sub-requests per call
        for start in range(0, len(batch_requests), AZURE_BATCH_MAX_SIZE):
            chunk = batch_requests[start:start + AZURE_BATCH_MAX_SIZE]
            response = self.session.post(url, json=chunk, headers=headers_batch)
            if response.status_code != 200:
                print(response.status_code)
                print(response.text)
                sys.exit(-1)

            # Each sub-response carries its own status code, so check them individually
            for sub_response in response.json().get('value', []):
                if sub_response.get('code') not in (200, 201):
                    print(sub_response.get('code'))
                    print(sub_response.get('body'))
                    sys.exit(-1)

    @staticmethod
    def get_num_epics_features(work_item_ancestry_table):
        if work_item_ancestry_table is None:
            return [0, 0]
        
        epics = [item.grandparent for item in work_item_ancestry_table]
        features = [item.parent for item in work_item_ancestry_table]
        
        # Remove 'None' entries 
        epics = [x for x in epics if x is not None]
        features = [x for x in features if x is not None]

        return [len(set(epics)), len(set(features))]

    @staticmethod
    def pretty_print_table(work_item_ancestry_table):
        """
        Pretty-Print the work item table, showing the corresponding grandparent epics
        """
        print("Resulting stack rank:\n")
        epics_section_started = False
        out = ""
        for i, item in enumerate(work_item_ancestry_table):
            if not epics_section_started and item.item_type in {"Requirement", "Activity"}:
                out += "-" * 160 + "\n"
                epics_section_started = True

            out += "\t" + str(i)
            out += "\t" + f"{item.item_type[:15]:<15}"
            out += "\t" + f"{item.item_title[:65]:<65}"

            if item.grandparent_title is not None: 
                out += "\t"
                
                previous_epic = ""
                if i > 0:
                    previous_epic = work_item_ancestry_table[i-1].grandparent_title
                next_epic = ""
                if i < len(work_item_ancestry_table)-1:
                    next_epic = work_item_ancestry_table[i+1].grandparent_title
                
                if item.grandparent_title != previous_epic:
                    out += "┌ " 
                elif item.grandparent_title != next_epic:
                    out += "└ " 
                else:
                    out += "│ "
                
                out += f"{item.grandparent_title[:65]:<65}"

            out += "\n"
            
        return out
