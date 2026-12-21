DELETE FROM project_heads;
INSERT INTO project_heads(common,path,kind,origin)
SELECT g.common,g.path,g.kind,coalesce(c.category,g.origin)
FROM (
    SELECT common,path,kind,origin,row_number() OVER (
        PARTITION BY common ORDER BY kind='worktree',kind='bare',path
    ) AS rank FROM git_roots
) AS g LEFT JOIN project_categories c ON g.common=c.common
WHERE rank=1;
