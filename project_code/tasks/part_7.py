# Task Manager (Beginner project) - code up to Part 7 of 7

# ===== RECAP: built in Part 1 =====
# Task Manager - Part 1: tasks are dictionaries stored in a list
tasks = []

def add_task(tasks, title, priority="medium"):
    next_id = 1
    for existing in tasks:
        if existing["id"] >= next_id:
            next_id = existing["id"] + 1
    task = {"id": next_id, "title": title, "priority": priority, "done": False}
    tasks.append(task)
    return task

add_task(tasks, "Learn Python functions", "high")
add_task(tasks, "Buy groceries")
add_task(tasks, "Read for 20 minutes", "low")
print(f"{len(tasks)} tasks created")
print(tasks[0])

# ===== RECAP: built in Part 2 =====
# Task Manager - Part 2: show the tasks
def list_tasks(tasks):
    if not tasks:
        print("No tasks yet.")
        return
    for task in tasks:
        box = "[x]" if task["done"] else "[ ]"
        print(f"{task['id']:>2}. {box} {task['title']}  ({task['priority']})")

list_tasks(tasks)

# ===== RECAP: built in Part 3 =====
# Task Manager - Part 3: complete and delete
def complete_task(tasks, task_id):
    for task in tasks:
        if task["id"] == task_id:
            task["done"] = True
            return True
    return False

def delete_task(tasks, task_id):
    for task in tasks:
        if task["id"] == task_id:
            tasks.remove(task)
            return True
    return False

print(complete_task(tasks, 1))
print(delete_task(tasks, 2))
print(delete_task(tasks, 99))     # no such id
list_tasks(tasks)

# ===== RECAP: built in Part 4 =====
# Task Manager - Part 4: safe input handling
def safe_add_task(tasks, title, priority="medium"):
    title = title.strip()
    if not title:
        raise ValueError("Task title cannot be empty")
    return add_task(tasks, title, priority)

def parse_id(text):
    try:
        return int(text)
    except ValueError:
        print(f"'{text}' is not a valid id")
        return None

try:
    safe_add_task(tasks, "   ")
except ValueError as error:
    print(f"Error: {error}")

print(parse_id("abc"))
print(parse_id("3"))

# ===== RECAP: built in Part 5 =====
# Task Manager - Part 5: sorting and filtering
priority_rank = {"high": 0, "medium": 1, "low": 2}

def by_priority(task):
    return priority_rank[task["priority"]]

safe_add_task(tasks, "Prepare tomorrow's lesson", "high")
safe_add_task(tasks, "Tidy the desk", "low")

print("Sorted by priority")
list_tasks(sorted(tasks, key=by_priority))

pending = list(filter(lambda task: not task["done"], tasks))
print("\nPending only")
list_tasks(pending)

# ===== RECAP: built in Part 6 =====
# Task Manager - Part 6: save and load with JSON
import json
from pathlib import Path

TASKS_FILE = Path("tasks_demo.json")

def save_tasks(tasks, path=TASKS_FILE):
    with open(path, "w", encoding="utf-8") as file:
        json.dump(tasks, file, indent=2)

def load_tasks(path=TASKS_FILE):
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)

save_tasks(tasks)
reloaded = load_tasks()
print(f"Saved and reloaded {len(reloaded)} tasks")
list_tasks(reloaded)

# ===== NEW IN PART 7 (today's code) =====
# Task Manager - Part 7: the menu loop
simulated_inputs = iter(["add Water the plants", "done 1", "list", "delete 3", "quit"])

def ask(prompt):
    answer = next(simulated_inputs)       # on your computer: return input(prompt)
    print(f"{prompt}{answer}")
    return answer

def run_menu(tasks):
    print("\nTASK MANAGER  (add <title> | done <id> | delete <id> | list | quit)")
    while True:
        command = ask("> ").strip()
        action, _, argument = command.partition(" ")

        if action == "add":
            try:
                safe_add_task(tasks, argument)
            except ValueError as error:
                print(f"Error: {error}")
        elif action in ("done", "delete"):
            task_id = parse_id(argument)
            if task_id is not None:
                worked = complete_task(tasks, task_id) if action == "done" else delete_task(tasks, task_id)
                print("OK" if worked else "No task with that id")
        elif action == "list":
            list_tasks(tasks)
        elif action == "quit":
            save_tasks(tasks)
            print("Tasks saved. Goodbye!")
            break
        else:
            print("Unknown command")

run_menu(tasks)
